"""Readers serve the last published index as a consistent snapshot (Kata zdda).

``context_index.freshness`` is the strict check: it refuses an index whose inputs changed in any way, and
publication and evals keep using it. A reader does not: ``assess`` splits what changed into

* **pending**: documents the manifest selects that the published index does not hold (added since the
  last build). Readers serve the snapshot and report ``pending_documents`` (and up to ``LISTED`` paths).
* **document-stale**: a published document whose source changed or went missing, whose selection entry,
  catalog pins or review events changed, or that a newer catalog version supersedes. Only that document
  is refused (``get`` returns status ``stale``) or left out of search (``stale_paths``).
* **whole-index** reasons, as before: engine, schema, policy, audience or corpus metadata changed, or
  the context rules changed. A published document the manifest no longer selects is document-stale
  (``deselected``): never served, but it does not refuse unrelated reads.

The strict check runs first; only when it reports something does ``assess`` classify the difference.
"""
from contextlib import closing
import json
import os

from tools import policy
from tools.context_index import context_index as index, proof_cache

LISTED = 20
WHOLE_IGNORED = ("manifest_hash", "rendition_identity")


class State:
    """What a reader may serve: ``reasons`` (whole-index refusals), ``pending`` paths, ``stale`` as
    ``{path: reason}``, the ``published_at`` stamp and the ``config`` the index was published from."""

    def __init__(self, reasons=(), pending=(), stale=None, published_at=None, config=None):
        self.reasons, self.pending = list(reasons), list(pending)
        self.stale, self.published_at, self.config = dict(stale or {}), published_at, config

    def listed(self):
        """Up to ``LISTED`` stale documents as ``[{path, reason}]``, sorted by path."""
        return [{"path": path, "reason": reason} for path, reason in sorted(self.stale.items())[:LISTED]]

    def stamp(self, result):
        """``result`` (a dict) with the pending, published-at and (when any document is stale) ``stale_paths``
        fields every reader response carries."""
        if isinstance(result, dict):
            result.update(index_published_at=self.published_at, pending_documents=len(self.pending),
                          pending_paths=self.pending[:LISTED])
            if self.stale:
                result["stale_paths"] = self.listed()
        return result


def resolve(root, manifest=None, db=None):
    """``(manifest path, live config, manifest hash, index path)`` a reader opens the published index with."""
    manifest = policy.selection_path(root, manifest)
    config, manifest_hash = index.load_manifest(manifest, root)
    return manifest, config, manifest_hash, index.validate_db_path(
        root, db or root / policy.validate_instance_roots(root)["context_index_db"])


class Reader:
    """One published-snapshot read: ``begin`` assesses the snapshot, ``recheck`` refuses a result assembled
    across a change, ``stamp`` adds the response fields. A reader that keeps the index open for its queries
    passes ``connection``: both checks use it, so the result is one file's snapshot. One that does not
    (``Selection``) opens the index afresh for each check, so a publication swapped in meanwhile is a change."""

    def __init__(self, root, manifest, db, config, manifest_hash, *, connection=None):
        self.root, self.manifest, self.db = root, manifest, db
        self.live, self.manifest_hash, self.connection, self.state = config, manifest_hash, connection, None

    def assess(self):
        """The ``State`` now, refused or not."""
        if self.connection is not None:
            return assess(self.connection, self.root, self.manifest, self.db, self.live, self.manifest_hash)
        with closing(index.readonly(self.db)) as fresh:
            return assess(fresh, self.root, self.manifest, self.db, self.live, self.manifest_hash)

    def begin(self, prefix="Index is stale; run build. ", before_refusal=None):
        """Assess and keep the state; a whole-index reason refuses (``before_refusal(state)`` runs first)."""
        self.state = self.assess()
        if self.state.reasons:
            if before_refusal is not None:
                before_refusal(self.state)
            index.fail(prefix + "; ".join(self.state.reasons))
        return self.state

    def recheck(self):
        """Refuse the result when a whole-index input, or the published, pending or stale sets, changed since ``begin``."""
        after = self.assess()
        if after.reasons or (after.stale, after.pending, after.published_at) != (
                self.state.stale, self.state.pending, self.state.published_at):
            index.fail("Index became stale during read; run build. " + (
                "; ".join(after.reasons) or "The published snapshot changed"))

    def stamp(self, result):
        return self.state.stamp(result)


def published_at(connection):
    row = connection.execute("SELECT value FROM metadata WHERE key='published_at'").fetchone()
    return row[0] if row else None


def _entries(config):
    """``{path: entry}`` of every selected document and rendition."""
    return {item["path"]: item for item in [*config["documents"], *config.get("renditions", [])]}


def assess(connection, root, manifest, db, config, manifest_hash, *, reuse=True):
    """The ``State`` a reader serves for the index ``connection`` reads against the live manifest."""
    recorded = dict(connection.execute("SELECT key,value FROM metadata")).get("manifest_hash")
    if recorded is not None and recorded != manifest_hash:
        # The manifest moved since publication: classify directly, never pinning the live selection
        # (pending entries have no pins to read), and read the stores once under the remembered pass.
        return install(connection, _classify(connection, root, manifest, db, config, manifest_hash))
    try:
        reasons = index.freshness(connection, root, manifest, db, config, manifest_hash, reuse=reuse)
    except index.IndexError_ as error:
        # A pin the catalog contradicts refuses the whole index only when a whole-index input changed too.
        if _whole(connection, root, config, manifest_hash):
            raise
        reasons = [str(error)]
    if not reasons:
        # Fresh by the strict check: the live manifest is the published one, so nothing is pending or
        # replaced and no store is read here (a proof-cache hit stays a hit).
        return install(connection, State(published_at=published_at(connection), config=config))
    return install(connection, _classify(connection, root, manifest, db, config, manifest_hash))


def _whole(connection, root, config, manifest_hash):
    """Whole-index reasons: a missing table or changed engine, schema, policy, audience or corpus metadata."""
    missing = index.schema_reasons(connection)
    if missing:
        return missing
    actual = dict(connection.execute("SELECT key,value FROM metadata"))
    expected = index.metadata_expected(root, manifest_hash, config, rendition_identity="")
    return [f"metadata changed: {key}" for key in expected
            if key not in WHOLE_IGNORED and actual.get(key) != expected[key]]


def _classify(connection, root, manifest, db, config, manifest_hash):
    whole = _whole(connection, root, config, manifest_hash)
    if whole:
        return State(whole)
    row = connection.execute("SELECT config FROM published_selection").fetchone()
    published = json.loads(row[0]) if row else None
    if published is None:
        return State(["published selection missing; run build"])
    old, new = _entries(published), _entries(config)
    if published["context_rules"] != config["context_rules"]:
        return State(["manifest changed: context_rules"])
    # A document the manifest no longer selects (retired by qualification, deselected, replaced) is
    # never served as current, but it is stale alone: unrelated documents stay readable until the
    # next publication drops it, whatever else changed (added, edited, aborted run, --no-publish).
    stale = {path: "deselected" for path in old if path not in new}
    stale.update({path: "selection-changed" for path in old if path in new and old[path] != new[path]})
    stale.update(_changed(connection, root, db, published, new, stale, config, manifest_hash))
    if index.load_manifest(manifest, root)[1] != manifest_hash:
        return State(["manifest changed during read"])
    return State(pending=sorted(set(new) - set(old)), stale=stale,
                 published_at=published_at(connection), config=published)


def _changed(connection, root, db, published, current, known, current_config, manifest_hash):
    """``{path: reason}`` of published documents whose source, pins, reviews or catalog version changed."""
    found = {}
    stored = dict(connection.execute(
        "SELECT path,hash FROM documents WHERE path NOT IN (SELECT path FROM rendition_documents)"))
    for document in published["documents"]:
        path = document["path"]
        if path in known:
            continue
        try:
            actual = index.digest(index.source_path(root, path).read_bytes())
        except (index.IndexError_, OSError):
            found[path] = "source-unavailable"
            continue
        if actual != stored.get(path):
            found[path] = "source-changed"
    chosen = {item["path"] for item in published.get("renditions", [])} - set(known)
    if not chosen:
        return found
    # Pins, replacements and review events are read from the stores once, and remembered while the
    # stores, the published index and the live manifest are unchanged (a repeated read opens none).
    classified = proof_cache.identity(
        root, current_config, db, lambda: json.dumps(_stores(root, connection, published, current_config, chosen),
                                                     sort_keys=True),
        kind="snapshot", extra=_memo_key(db, manifest_hash))
    found.update(json.loads(classified))
    return found


def _memo_key(db, manifest_hash):
    info = os.stat(db)
    return json.dumps([manifest_hash, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns])


def _stores(root, connection, published, live, chosen):
    """``{path: reason}`` of ``chosen`` published renditions whose catalog pins, replacement or review
    events changed. One pass over each store; a registration the catalog contradicts is that rendition's
    alone."""
    api = index.rendition_api(root)
    recorded = dict(connection.execute("SELECT path,pin FROM document_pins"))
    by_path = {item["path"]: item for item in live.get("renditions", [])}
    found = {}
    live_pins = index.renditions.pinned_pins(root, {**published, "renditions": [
        by_path[path] for path in sorted(chosen)]}, api, chosen)
    for path in sorted(chosen):
        if live_pins.get(path) is None:
            found[path] = "registration-changed"
        elif live_pins[path] != recorded.get(path):
            found[path] = "source-changed"
    rest = chosen - set(found)
    found.update({path: "superseded" for path in
                  index.renditions.selected_successors(root, published, live, api, rest)})
    return {**found, **_reviews(root, published, rest - set(found))}


def _reviews(root, published, chosen):
    """Renditions citing a review event that is gone or corrected since publication."""
    cited = [item for item in published.get("renditions", [])
             if item["path"] in chosen and item.get("review_event_ids")]
    if not cited:
        return {}
    from tools.review_events import event_reader
    reading = event_reader.read_snapshot(root)
    return {item["path"]: "review-superseded" for item in cited
            if any(reading.event(event) is None or reading.superseded_by(event) is not None
                   for event in item["review_event_ids"])}


def install(connection, state):
    """Record ``state.stale`` on ``connection`` (a temporary table) so reads can leave those documents out."""
    connection.execute("CREATE TEMP TABLE IF NOT EXISTS stale_documents (path TEXT PRIMARY KEY, reason TEXT)")
    connection.execute("DELETE FROM temp.stale_documents")
    connection.executemany("INSERT INTO temp.stale_documents VALUES (?,?)", sorted(state.stale.items()))
    return state

