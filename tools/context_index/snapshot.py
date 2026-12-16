"""Readers serve the last published index as a consistent snapshot (Kata zdda).

``context_index.freshness`` is the strict check: it refuses an index whose inputs changed in any way, and
publication and evals keep using it. A reader does not: ``assess`` splits what changed into

* **pending**: documents the manifest selects that the published index does not hold (added since the
  last build). Readers serve the snapshot and report ``pending_documents`` (and up to ``LISTED`` paths).
* **document-stale**: a published document whose source changed or went missing, whose selection entry,
  catalog pins or review events changed, or that a newer catalog version supersedes. Only that document
  is refused (``get`` returns status ``stale``) or left out of search (``stale_paths``).
* **whole-index** reasons, as before: engine, schema, policy, audience or corpus metadata changed, a
  published document is no longer selected, or the context rules changed.

The strict check runs first; only when it reports something does ``assess`` classify the difference.
"""
from datetime import datetime, timezone
import json

from tools.context_index import context_index as index

LISTED = 20
WHOLE_IGNORED = ("manifest_hash", "rendition_identity")


class State:
    """What a reader may serve: ``reasons`` (whole-index refusals), ``pending`` paths, ``stale`` as
    ``{path: reason}``, the ``published_at`` stamp and the ``config`` the index was published from."""

    def __init__(self, reasons=(), pending=(), stale=None, published_at=None, config=None):
        self.reasons, self.pending = list(reasons), list(pending)
        self.stale, self.published_at, self.config = dict(stale or {}), published_at, config

    def stamp(self, result):
        """``result`` (a dict) with the pending and published-at fields every reader response carries."""
        if isinstance(result, dict):
            result.update(index_published_at=self.published_at, pending_documents=len(self.pending),
                          pending_paths=self.pending[:LISTED])
        return result


def published_at(connection):
    row = connection.execute("SELECT value FROM metadata WHERE key='published_at'").fetchone()
    return row[0] if row else None


def _entries(config):
    """``{path: entry}`` of every selected document and rendition."""
    return {item["path"]: item for item in [*config["documents"], *config.get("renditions", [])]}


def assess(connection, root, manifest, db, config, manifest_hash, *, reuse=True):
    """The ``State`` a reader serves for the index ``connection`` reads against the live manifest."""
    try:
        reasons = index.freshness(connection, root, manifest, db, config, manifest_hash, reuse=reuse)
    except index.IndexError_ as error:
        # A pin the catalog contradicts refuses the whole index only when a whole-index input changed too.
        if _whole(connection, root, config, manifest_hash):
            raise
        reasons = [str(error)]
    if not reasons:
        # Fresh by the strict check; a newer catalog version of a published original still supersedes it.
        paths = {item["path"] for item in config.get("renditions", [])}
        newer = index.renditions.newer_versions(root, config, index.rendition_api(root), paths) if paths else ()
        return install(connection, State(stale={path: "superseded" for path in newer},
                                         published_at=published_at(connection), config=config))
    return install(connection, _classify(connection, root, manifest, db, config, manifest_hash, reuse))


def _whole(connection, root, config, manifest_hash):
    """Whole-index reasons: a missing table or changed engine, schema, policy, audience or corpus metadata."""
    missing = index.schema_reasons(connection)
    if missing:
        return missing
    actual = dict(connection.execute("SELECT key,value FROM metadata"))
    expected = index.metadata_expected(root, manifest_hash, config, rendition_identity="")
    return [f"metadata changed: {key}" for key in expected
            if key not in WHOLE_IGNORED and actual.get(key) != expected[key]]


def _classify(connection, root, manifest, db, config, manifest_hash, reuse):
    whole = _whole(connection, root, config, manifest_hash)
    if whole:
        return State(whole)
    row = connection.execute("SELECT config FROM published_selection").fetchone()
    published = json.loads(row[0]) if row else None
    if published is None:
        return State(["published selection missing; run build"])
    old, new = _entries(published), _entries(config)
    removed = sorted(set(old) - set(new))
    if removed:
        return State([f"document no longer selected: {path}" for path in removed[:LISTED]])
    if published["context_rules"] != config["context_rules"]:
        return State(["manifest changed: context_rules"])
    stale = {path: "selection-changed" for path in old if old[path] != new[path]}
    stale.update(_changed(connection, root, published, new, stale))
    if index.load_manifest(manifest, root)[1] != manifest_hash:
        return State(["manifest changed during read"])
    return State(pending=sorted(set(new) - set(old)), stale=stale,
                 published_at=published_at(connection), config=published)


def _changed(connection, root, published, current, known):
    """``{path: reason}`` of published documents whose source, pins, reviews or catalog version changed."""
    found = {}
    stored = dict(connection.execute(
        "SELECT path,hash FROM documents WHERE path NOT IN (SELECT path FROM rendition_documents)"))
    for document in published["documents"]:
        path = document["path"]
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
    api = index.rendition_api(root)
    recorded = dict(connection.execute("SELECT path,pin FROM document_pins"))
    live = _pins(root, published, current, api, chosen, found)
    found.update({path: "source-changed" for path in chosen
                  if path not in found and live.get(path) != recorded.get(path)})
    chosen -= set(found)
    found.update({path: "superseded" for path in index.renditions.newer_versions(root, published, api, chosen)})
    return {**found, **_reviews(root, published, chosen - set(found))}


def _pins(root, published, current, api, chosen, found):
    """The live pins of ``chosen`` renditions. A registration the catalog now contradicts makes that
    rendition stale alone (recorded in ``found``); the others are read as usual."""
    def read(paths):
        return index.renditions.pinned_pins(root, {**published, "renditions": [
            current[path] for path in sorted(paths)]}, api, set(paths))
    try:
        return read(chosen)
    except index.IndexError_:
        pass
    live = {}
    for path in sorted(chosen):
        try:
            live.update(read([path]))
        except index.IndexError_:
            found[path] = "registration-changed"
    return live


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


def stamp_stale(result, state):
    """The ``stale_paths`` of a search-like ``result``: documents left out because they changed."""
    if isinstance(result, dict) and state.stale:
        result["stale_paths"] = [{"path": path, "reason": reason}
                                 for path, reason in sorted(state.stale.items())[:LISTED]]
    return result
