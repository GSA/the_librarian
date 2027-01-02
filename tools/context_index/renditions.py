"""Explicitly selected, registered extraction records; never a raw-intake crawl."""

import hashlib
import json
import math
import os
import re
import stat
from bisect import bisect_right
from pathlib import Path, PurePosixPath

from tools.context_index import confidence, forked, inline_data, qualification, proof_cache


# One instance publishes a reviewed cohort (tens of thousands of files), not a hand-picked handful.
# Sized for a 36,000-document cohort at the observed acceptance rate (about 13,000 selections) with
# headroom; publish cost and manifest rewrite cost at this size are in docs/design/current-state/intake-and-review.md ("Publishing a cohort-sized manifest").
MAX_SELECTIONS = 75000
DOCLING_MAX_PAGES = 100
DOCLING_MAX_RECORDS = 10000
DOCLING_RENDER_SCALE = 3.0
DOCLING_MAX_PAGE_PIXELS = 32_000_000


def _eligible_pattern(root=None):
    from tools import policy
    prefix = re.escape(policy.storage_roots(root)["extractions_home"])
    return re.compile(prefix + r"/D\d+/[a-f0-9]{64}/extraction\.json")


def eligible(path, root=None):
    return isinstance(path, str) and bool(_eligible_pattern(root).fullmatch(path))


def validate(config, engine, root=None):
    selections = config.get("renditions", [])
    if not isinstance(selections, list) or len(selections) > MAX_SELECTIONS:
        engine.fail(f"renditions must be a list of at most {MAX_SELECTIONS} explicit selections")
    seen, valid_contexts = set(), set()
    # Read the storage policy once per manifest, not once per selection.
    pattern = _eligible_pattern(root) if selections else None
    for item in selections:
        validate_item(item, engine, pattern, seen, valid_contexts)


FORMATS = frozenset({"gemini-txt", "text", "mhtml", "odt", "docling", "pdf-text", "ocr", "converted",
                     "pdf-pages"})
# Page-located line renditions of PDFs and images (tools/extraction/pdf_image.py, pdf_pages.py).
PAGE_LINE_FORMATS = frozenset({"pdf-text", "ocr", "pdf-pages"})
# Markdown renditions (converter output, and text renditions of .md originals) also get one search
# section per heading span, so terms on different lines of one passage match together. A span larger
# than this many characters of extraction JSON is split into whole-record chunks.
MAX_HEADING_SECTION_CHARS = 24000
MARKDOWN_SUFFIXES = (".md", ".markdown")
_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?)|[ \t]*)$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def validate_item(item, engine, pattern, seen, valid_contexts):
    """Check one selection and add its path to ``seen``; ``pattern`` is ``_eligible_pattern(root)``.

    ``seen`` holds the paths already accepted (a duplicate is refused) and ``valid_contexts`` the
    context lists already proven, so a caller adding one selection to a validated manifest can
    check just that selection against the state it kept.
    """
    engine.fields(item, ("path", "sha256", "receipt_id", "format", "context"),
                  "Rendition selection", optional=("review_event_ids",))
    if not _valid_selection(item, pattern, seen):
        engine.fail("Invalid or duplicate rendition selection")
    review_ids = item.get("review_event_ids")
    if (item["format"] == "docling" or review_ids is not None) and not _unique_review_ids(review_ids):
        engine.fail("Docling selection requires unique review_event_ids" if item["format"] == "docling"
                    else "Reviewed extraction selection requires unique review_event_ids")
    if not item["context"]:
        engine.fail("Rendition selection requires maintained source context")
    _validate_context(item["context"], engine, valid_contexts)
    seen.add(item["path"])


def _valid_selection(item, pattern, seen):
    path = item["path"]
    return (isinstance(path, str) and bool(pattern.fullmatch(path)) and path not in seen
            and PurePosixPath(path).parts[-3] == item["receipt_id"]
            and isinstance(item["format"], str) and item["format"] in FORMATS
            and isinstance(item["sha256"], str) and bool(re.fullmatch(r"[a-f0-9]{64}", item["sha256"])))


def _unique_review_ids(review_ids):
    return (isinstance(review_ids, list) and bool(review_ids)
            and all(isinstance(event_id, str) and re.fullmatch(r"rev-[a-z0-9-]{1,100}", event_id)
                    for event_id in review_ids)
            and len(review_ids) == len(set(review_ids)))


def _validate_context(context, engine, valid_contexts):
    key = (tuple(context) if isinstance(context, list)
           and all(type(locator) is str for locator in context) else None)
    if key is not None and key in valid_contexts:
        # Identical context lists get identical answers within one manifest check.
        return
    engine.validate_context(context)
    if any(not engine.eligible(engine.canonical_locator(locator).partition("#")[0])
           for locator in context):
        engine.fail("Rendition context must select maintained Markdown")
    if key is not None:
        valid_contexts.add(key)


def _checker(root, engine, stamps=None):
    """A ``no_symlinks`` that looks only at the components below ``root``.

    The instance root's own ancestors are checked once per call, not once per selected file; every
    component below it (the extraction directories and the file) is checked each time. A path that
    is not below the root takes the full check.

    With ``stamps`` (``proof_cache.Stamps``) the stat of each file returned is recorded just before the
    caller reads it, so a later reuse of the verification can prove the file unchanged; a path the
    checker cannot stamp marks the record incomplete.
    """
    top = str(engine.no_symlinks(root))
    prefix = top.rstrip(os.sep) + os.sep

    def check(path):
        name = os.path.abspath(path)
        if not name.startswith(prefix) or ".." in Path(path).parts:
            if check.stamps is not None:
                check.stamps.incomplete = True
            return engine.no_symlinks(path)
        current, info, walked = top, None, []
        for part in name[len(prefix):].split(os.sep):
            if info is not None:
                walked.append((current, [info.st_dev, info.st_ino]))
            current = current + os.sep + part
            try:
                info = os.lstat(current)
                if stat.S_ISLNK(info.st_mode):
                    if check.stamps is not None:
                        check.stamps.incomplete = True
                    return engine.no_symlinks(path)
            except OSError:
                if check.stamps is not None:
                    check.stamps.incomplete = True
                break  # nothing at or below a missing component can be a symlink; the read fails next
        if check.stamps is not None and info is not None:
            check.stamps.add(name, info, walked)
        return Path(name)
    check.stamps = stamps  # swappable: one selection's files are stamped on their own (see ``inputs``)
    return check


SOURCE_FIELDS = ("receipt_id", "artifact_id", "source_ids", "path", "sha256", "bytes", "audience",
                 "handling_refs")
PAYLOAD_FIELDS = {
    "gemini-txt": ("format", "scope", "warnings", "lines", "precedence"),
    "text": ("format", "scope", "warnings", "lines", "bom_bytes", "ends_with_terminator"),
    "mhtml": ("format", "scope", "warnings", "lines", "method", "parts"),
    "pdf-text": ("format", "scope", "warnings", "lines", "source_format", "method", "pages"),
    "ocr": ("format", "scope", "warnings", "lines", "source_format", "method", "pages"),
    "converted": ("format", "scope", "warnings", "lines", "conversion"),
    "pdf-pages": ("format", "scope", "warnings", "lines", "source_format", "method", "pages", "page_count",
                  "unread_pages"),
}
ODT_PAYLOAD_FIELDS = ("format", "scope", "warnings", "nodes", "xml_sha256", "members", "unrendered_features")
SELECTION_NOTES = {
    "gemini-txt": "Transcript-classified records only; generated notes and footer not indexed.",
    "text": "All byte-mapped physical text lines explicitly selected; decoding is not review.",
    "mhtml": "All converted plain-text lines of the decoded MIME HTML parts explicitly selected; "
             "conversion is not review.",
    "docling": "Strictly qualified selected Docling structural records.",
    "pdf-text": "All non-blank lines of the PDF's embedded text layer, by page; tables and layout are not kept.",
    "ocr": "All machine OCR/layout lines, by page; characters and reading order may be misread.",
    "converted": "All Markdown lines machine-converted from an office/RTF original explicitly selected; "
                 "conversion is not review.",
    "pdf-pages": "All non-blank lines of every page (text layer, else machine OCR of that page), by page; "
                 "a page that could not be read is a placeholder line.",
}
ODT_SELECTION_NOTE = "Located XML records only; text rendition, not a rendered or approved view."
DOCLING_CITATION = ("Docling packet line ranges are null; source_location gives the exact retained-extraction "
                    "byte range, JSON pointer, self_ref and page/bounding-box provenance.")
EXTRACTION_CITATION = ("Packet line ranges cite extraction JSON, not original lines or pages. "
                       "Resolve source_location for the original line, byte range or XML member/element. "
                       "Extraction and retrieval are not new review, corroboration or acceptance.")
PAYLOAD_METADATA = ("precedence", "xml_sha256", "unrendered_features", "bom_bytes", "ends_with_terminator",
                    "method", "parts", "source_format", "conversion", "page_count", "unread_pages")


def inputs(root, config, engine, review_snapshot=None, *, keep=True, stamps=None):
    """Verify every selected extraction, original and sidecar in full; return ``(kept, identity)``.

    This is the publication check: it opens and re-hashes each file. Without ``keep`` only the
    identity is returned, so one extraction is held at a time instead of every payload. The identity
    is a function of what the catalog pinned (``pin_identity``), the same value ``pinned_identity``
    computes without opening any file. ``stamps`` (``proof_cache.Stamps``) records the stat identity of each
    file read, so the verification can be reused while none of them changes (Kata 09np).
    """
    selections = config.get("renditions", [])
    if not selections:
        return [], ""
    no_symlinks = _checker(root, engine, stamps)
    catalog = engine.load_catalog()
    reviewed = any(item["format"] == "docling" or "review_event_ids" in item for item in selections)
    if reviewed and review_snapshot is None:
        review_snapshot = engine.load_event_reader().read_snapshot(root, full=True)
    # One validated snapshot for every selected receipt, not one per rendition and not two.
    snapshot, receipt_records = catalog.receipt_snapshot(
        root, [item["receipt_id"] for item in selections], limit=100)
    work = _Work(root, engine, catalog, snapshot, receipt_records, review_snapshot, no_symlinks)
    review_state = review_snapshot.state["state_token"] if reviewed else None
    superseded_rows = superseded(root, config, engine)
    if not keep and len(selections) >= PARALLEL_MIN:
        found = _parallel_identity(work, selections, stamps)
        if found is not None:
            return [], engine.digest(_combine(found, review_state, superseded_rows).encode("utf-8"))
    result, pieces = [], []
    for item in selections:
        taken = None
        if stamps is not None and keep:
            # Each selection's files are stamped on their own, so the index can record, per document, what
            # an incremental publication later compares by stat instead of reading the file again.
            taken = proof_cache.Stamps()
            no_symlinks.stamps = taken
        piece, kept = _check_selection(work, item)
        if keep:
            result.append((*kept, _pin(piece), _stamp_record(root, taken)))
        if taken is not None:
            stamps.merge(taken.files, taken.dirs, taken.incomplete)
        pieces.append(piece)
    return result, engine.digest(_combine(pieces, review_state, superseded_rows).encode("utf-8"))


def _stamp_record(root, taken):
    """JSON of the stat identity of the files (and the directories walked to reach them) one selection's check
    read, names relative to ``root``, or ``""``.

    Empty when a path could not be stamped or any file was too new to trust (``proof_cache``'s racy rule:
    a rewrite could have kept the same coarse stamp); the document is then verified in full next time."""
    if taken is None or taken.incomplete or not taken.files:
        return ""
    top = os.path.abspath(root) + os.sep
    files = {}
    for name, (signature, stamped) in taken.files.items():
        if signature[4] >= stamped - proof_cache.RACY_NS or not name.startswith(top):
            return ""
        files[name[len(top):]] = signature
    dirs = {}
    for name, key in taken.dirs.items():
        if not (name + os.sep).startswith(top):
            return ""
        dirs[name[len(top):]] = key
    return json.dumps({"files": files, "dirs": dirs}, sort_keys=True)


def _parsed(record):
    """``(files, dirs)`` of a stamp record, or None for an absent or malformed one."""
    try:
        found = json.loads(record) if record else None
        return found["files"], found["dirs"]
    except Exception:  # malformed: treated as a change
        return None


def _all_unchanged(root, parsed):
    """Whether every file and directory in ``parsed`` (a list of ``_parsed`` results) still has its recorded
    stat identity (a symlink in place of either differs); any doubt is a change. Each distinct directory
    and file is looked at once however many documents share it."""
    if any(item is None for item in parsed):
        return False
    try:
        dirs = {(name, tuple(key)) for _, found in parsed for name, key in found.items()}
        for name, key in dirs:
            info = os.lstat(os.path.join(root, name) if name else root)
            if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != key:
                return False
        for files, _ in parsed:
            for name, signature in files.items():
                info = os.lstat(os.path.join(root, name))
                if (not stat.S_ISREG(info.st_mode) or [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
                                                      info.st_ctime_ns] != signature):
                    return False
    except Exception:  # missing, unreadable or malformed: the full check decides, with its own message
        return False
    return True


def _stamped_unchanged(root, record):
    """Whether one document's recorded files and directories are unchanged (see ``_all_unchanged``)."""
    return _all_unchanged(root, [_parsed(record)])


STASH = {}  # the last Delta computed ({"delta": (identity, Delta)}): a build takes what its verification found


def take_delta(identity):
    """The Delta whose clean-build identity is ``identity``, if the last verification was incremental."""
    found = STASH.get("delta")
    return found[1] if found is not None and found[0] == identity else None


class NotIncremental(Exception):
    """The published index cannot be updated in place; the message is the visible fallback reason."""


MAX_DELTA = 2000


def events_active(item, snapshot):
    """Whether every review event ``item`` cites still exists and is not corrected (what a clean build requires)."""
    return all(snapshot.event(event_id) is not None and snapshot.superseded_by(event_id) is None
               for event_id in item.get("review_event_ids") or ())


class Delta:
    """What an incremental publication must write: ``kept`` (the changed selections, verified in full),
    the selection ``identity`` a clean build would compute, the ``superseded`` rows and ``removed`` paths."""

    def __init__(self, kept, identity, superseded, removed, trusted, root):
        self.kept, self.identity, self.superseded = kept, identity, superseded
        self.removed, self.trusted, self._root = removed, trusted, root
        self._parsed = [_parsed(record) for record in trusted.values()]

    @property
    def unchanged(self):
        return len(self.trusted)

    def still_trusted(self):
        """Whether every file an unchanged selection was trusted by still has its recorded stat identity."""
        return _all_unchanged(self._root, self._parsed)

    @property
    def changed(self):
        return [item["path"] for item, *_ in self.kept]


def delta_inputs(root, config, engine, published, recorded, review_snapshot=None, *, stamps=None):
    """Verify only the selections that differ from the published index; return a ``Delta``.

    ``recorded`` is ``{path: (pin, stamp record)}`` from the published index. A selection is unchanged when
    its manifest entry equals the published one, the catalog's pins give the same per-document pin, every
    review event it cites is still active, and each retained file it read at publication still has the
    exact device, inode, size, mtime and ctime then recorded (a write always moves ctime), so none is
    opened. A file without a recorded stamp, or whose stamp differs, is verified in full. Every other
    selection (added, edited, re-pinned, or citing a corrected review) gets the full check ``inputs``
    gives, so an unreadable or altered file refuses here as it does in a clean build. The identity is
    the one ``inputs`` returns for the same selections. Raises ``NotIncremental`` when the delta is
    too large for an in-place update to pay.
    """
    selections = config.get("renditions", [])
    if not selections:
        raise NotIncremental("no renditions selected")
    reviewed = any(item["format"] == "docling" or "review_event_ids" in item for item in selections)
    if reviewed and review_snapshot is None:
        review_snapshot = engine.load_event_reader().read_snapshot(root, full=True)
    audiences = {}
    try:
        pieces, review_state, superseded_rows = _pinned(root, config, engine, review_snapshot, audiences=audiences)
    except engine.IndexError_ as error:
        # What the pins contradict is for the full verification to name, with its own message.
        raise NotIncremental("catalog pins contradict a selection") from error
    old = {item["path"]: item for item in published.get("renditions", [])}
    todo = [index for index, (item, piece) in enumerate(zip(selections, pieces))
            if old.get(item["path"]) != item or recorded.get(item["path"], ("",))[0] != _pin(piece)
            or (reviewed and not events_active(item, review_snapshot))]
    # Stat the recorded files of every other selection once, sharing each directory (one pass, not one per file).
    already = set(todo)
    rest = [index for index in range(len(selections)) if index not in already]
    parsed = {index: _parsed(recorded[selections[index]["path"]][1]) for index in rest}
    if not _all_unchanged(root, list(parsed.values())):
        todo = sorted({*todo, *(index for index in rest if not _all_unchanged(root, [parsed[index]]))})
    changed = set(todo)
    trusted = {item["path"]: recorded[item["path"]][1] for index, item in enumerate(selections)
               if index not in changed}
    live = {item["path"] for item in selections}
    removed = sorted(path for path in old if path not in live)
    if len(todo) + len(removed) > MAX_DELTA or (len(selections) >= 50 and len(todo) * 2 > len(selections)):
        raise NotIncremental("delta too large for an in-place update")
    kept = []
    if todo:
        chosen = [selections[index] for index in todo]
        no_symlinks = _checker(root, engine, None)
        catalog = engine.load_catalog()
        from tools.catalog import pins
        with pins.snapshot(root) as keyed:
            if not keyed.indexed:
                raise NotIncremental("catalog lookup structures missing")
            snapshot, receipt_records = keyed.receipt_scope([item["receipt_id"] for item in chosen], limit=100)
        work = _Work(root, engine, catalog, snapshot, receipt_records, review_snapshot, no_symlinks)
        for index, item in zip(todo, chosen):
            taken = proof_cache.Stamps()
            no_symlinks.stamps = taken
            piece, found = _check_selection(work, item)
            if piece != pieces[index]:
                raise NotIncremental("verified record differs from its catalog pin")
            kept.append((*found, _pin(piece), _stamp_record(root, taken)))
            if stamps is not None:
                stamps.merge(taken.files, taken.dirs, taken.incomplete)
    identity = engine.digest(_combine(pieces, review_state, superseded_rows).encode("utf-8"))
    delta = Delta(kept, identity, superseded_rows, removed, trusted, root)
    # A retained extraction trusted by its stamp names the audience the catalog pins for its original (the
    # check above proved the extraction equals that registration), so the publication guards need not parse it.
    for path, record in trusted.items():
        try:
            signature = json.loads(record)["files"][path]
            proof_cache.TRUSTED_AUDIENCES[str(Path(root) / path)] = (tuple(signature), audiences[path])
        except (KeyError, ValueError, TypeError):
            pass
    if stamps is not None:
        # The files trusted by their recorded stamps stay under watch: the verification is reused only
        # while each still has the stat identity it was trusted by (as a file this process read would).
        stamps.allow_empty = True
        stamps.verifiers.append(delta.still_trusted)
    STASH["delta"] = (identity, delta)
    return delta


def _combine(pieces, review_state, superseded_rows=()):
    """The text a selection identity is hashed from: each selection's identity JSON, in order."""
    base = "[" + json.dumps(review_state) + ", [" + ", ".join(pieces) + "]]"
    if not superseded_rows:
        return base
    return "[" + base + ", " + json.dumps(list(superseded_rows), sort_keys=True) + "]"


def _pin(piece):
    """The per-document pin an index records for one selection's identity JSON."""
    return hashlib.sha256(piece.encode("utf-8")).hexdigest()


def pinned_identity(root, config, engine, review_snapshot=None):
    """The selection identity from what the stores pin, opening no selected file (Kata xv0n).

    The catalog records each selection's original, rendition, relationship and submission sidecar
    with the SHA-256 and size taken at ingest; review events bind the reviewed selections. Equal pins
    give the identity ``inputs`` computed after its full verification, so an index built from files
    that verified then is fresh while those pins and the review state are unchanged. A changed file is
    ``integrity.audit``'s to report, not this check's to refuse. Reading only the stores, it returns
    in seconds regardless of how many bytes the selected files hold.
    """
    selections = config.get("renditions", [])
    if not selections:
        return ""
    pieces, review_state, superseded_rows = _pinned(root, config, engine, review_snapshot)
    return engine.digest(_combine(pieces, review_state, superseded_rows).encode("utf-8"))


def pinned_pins(root, config, engine, paths):
    """``{path: pin}`` of the selections named in ``paths``, from the catalog's pins alone (no file opened).

    The same per-document pins a build records (``document_pins``); a snapshot reader compares them
    to find which indexed renditions changed without refusing the whole index."""
    chosen = {**config, "renditions": [i for i in config.get("renditions", []) if i["path"] in paths]}
    if not chosen["renditions"]:
        return {}
    pieces, _, _ = _pinned(root, chosen, engine, None, supersession=False, tolerant=True)
    return {item["path"]: None if isinstance(piece, Exception) else _pin(piece)
            for item, piece in zip(chosen["renditions"], pieces)}


def selected_successors(root, published, live, engine, paths):
    """The ``paths`` of published selections that a newer edition replaces in the live manifest.

    A published original is replaced when a ``version-of`` chain leads to an original whose receipt the
    live manifest selects but the published one does not (a pending replacement), within the same
    audience and policy boundary as ``_superseded`` (not excluded, original still allowed). A newer
    version the manifest does not select (unqualified, excluded, another audience) never hides it."""
    wanted = [item for item in published.get("renditions", []) if item["path"] in paths]
    published_receipts = {item["receipt_id"] for item in published.get("renditions", [])}
    pending = {item["receipt_id"] for item in live.get("renditions", [])} - published_receipts
    if not wanted or not pending:
        return set()
    from tools.catalog import pins
    found = set()
    with pins.snapshot(root) as snapshot:
        heads = {rid: json.loads(text) for rid, text in snapshot.texts(i["receipt_id"] for i in wanted).items()}
        roots = {item["path"]: heads[item["receipt_id"]]["data"]["artifact_id"]
                 for item in wanted if item["receipt_id"] in heads}
        records = {aid: json.loads(text) for aid, text in snapshot.texts(set(roots.values())).items()}
        audience = {path: records[aid]["data"].get("audience") for path, aid in roots.items() if aid in records}
        frontier = {path: [aid] for path, aid in roots.items() if aid in records}
        # Each published path walks the version chain on its own: two published editions of one chain share
        # nodes, so a visited set shared between them would hide a pending successor from the older one.
        visited = {path: set(ids) for path, ids in frontier.items()}
        for _ in range(MAX_SELECTIONS):
            children = snapshot.version_children({aid for ids in frontier.values() for aid in ids})
            ids = {child for kids in children.values() for child in kids}
            if not ids:
                break
            artifacts = {aid: json.loads(text) for aid, text in snapshot.texts(ids).items()}
            owners = {aid: art.get("data", {}).get("receipt_id") for aid, art in artifacts.items()
                      if art.get("kind") == "artifact" and isinstance(art.get("data", {}).get("receipt_id"), str)}
            receipts = {rid: json.loads(text) for rid, text in snapshot.texts(set(owners.values())).items()}
            next_frontier = {}
            for path, current in frontier.items():
                for aid in current:
                    for child in children.get(aid, ()):
                        # The same boundary as ``_superseded`` at every hop, not only the last.
                        if (not _in_boundary(child, artifacts.get(child, {}), receipts.get(owners.get(child), {}),
                                             audience.get(path), engine) or child in visited[path]):
                            continue
                        data = artifacts[child]["data"]
                        visited[path].add(child)
                        next_frontier.setdefault(path, []).append(child)
                        if data.get("receipt_id") in pending:
                            found.add(path)
            frontier = {path: ids for path, ids in next_frontier.items() if path not in found}
            if not frontier:
                break
    return found


def _pinned(root, config, engine, review_snapshot, supersession=True, tolerant=False, audiences=None):
    """``(pieces, review state, superseded rows)`` of ``config``'s selections from the catalog pins.

    With ``tolerant`` a selection the pins contradict yields its exception in place of its piece, so one
    catalog read reports every selection (a reader marks that one stale); otherwise it raises."""
    selections = config["renditions"]
    from tools.catalog import pins
    reviewed = any(item["format"] == "docling" or "review_event_ids" in item for item in selections)
    if reviewed and review_snapshot is None:
        review_snapshot = engine.load_event_reader().read_snapshot(root)
    review_state = review_snapshot.state["state_token"] if reviewed else None
    pieces = []
    with pins.snapshot(root) as snapshot:
        for start in range(0, len(selections), pins.CHUNK):
            part = selections[start:start + pins.CHUNK]
            receipts = snapshot.texts(item["receipt_id"] for item in part)
            heads = {receipt_id: json.loads(text) for receipt_id, text in receipts.items()}
            originals = snapshot.texts(head["data"]["artifact_id"] for head in heads.values())
            sidecars = snapshot.sidecars(originals)
            related = snapshot.texts(
                name for item in part for name in _rendition_ids(item))
            for item in part:
                try:
                    pieces.append(_pinned_piece(item, receipts, heads, originals, sidecars, related, engine))
                    if audiences is not None:
                        audiences[item["path"]] = json.loads(
                            originals[heads[item["receipt_id"]]["data"]["artifact_id"]])["data"]["audience"]
                except engine.IndexError_ as error:
                    if not tolerant:
                        raise
                    pieces.append(error)
        superseded_rows = _superseded(snapshot, selections, engine) if supersession else []
    return pieces, review_state, superseded_rows


def _in_boundary(artifact_id, artifact, receipt, audience, engine):
    """Whether the ``version-of`` hop ``artifact_id`` may supersede or be superseded within ``audience``.

    The one boundary ``_superseded`` and ``selected_successors`` apply at every hop (Kata ne30, #azg7): the
    record is an original artifact and the canonical original of its ``receipt``, is not excluded, belongs to
    ``audience`` and has a path the policy allows."""
    data = artifact.get("data", {})
    return (artifact.get("kind") == "artifact" and data.get("role") == "original"
            and receipt.get("kind") == "receipt" and receipt.get("data", {}).get("artifact_id") == artifact_id
            and data.get("coverage") != "excluded" and data.get("audience") == audience
            and bool(engine.original_allowed(data.get("path"))))


def _superseded(snapshot, selections, engine):
    """Bounded supersession rows for ``selections`` from one validated catalog ``snapshot``.

    Walks ``version-of`` original-artifact edges backward from selected active heads, keeping
    only unselected ancestor receipts whose original stays within the head's audience and policy
    boundary (Kata ne30, #azg7).
    """
    if not selections:
        return []
    selected_heads = {}
    for item in selections:
        selected_heads.setdefault(item["receipt_id"], (item["path"], _rendition_ids(item)[0]))
    receipt_texts = snapshot.texts(selected_heads)
    heads = {rid: json.loads(text) for rid, text in receipt_texts.items()}
    orig_texts = snapshot.texts(
        head["data"]["artifact_id"] for head in heads.values()
        if head.get("kind") == "receipt" and "artifact_id" in head.get("data", {})
    )
    originals = {aid: json.loads(text) for aid, text in orig_texts.items()}
    stamps = snapshot.committed_at(
        [*selected_heads, *(child_id for _, child_id in selected_heads.values())]
    )
    frontier = []
    visited = set()
    for head_receipt, (head_path, child_id) in selected_heads.items():
        head = heads.get(head_receipt, {})
        orig_id = head.get("data", {}).get("artifact_id")
        orig = originals.get(orig_id, {})
        if head.get("kind") != "receipt" or orig.get("kind") != "artifact":
            continue
        published_at = max(filter(None, (stamps.get(head_receipt), stamps.get(child_id))), default="")
        visited.add(orig_id)
        frontier.append((orig_id, head_receipt, head_path, orig["data"].get("audience"), published_at))
    found = {}
    distance = 1
    while frontier and distance <= MAX_SELECTIONS:
        parents_by_from = snapshot.version_parents([item[0] for item in frontier])
        if not parents_by_from:
            break
        candidate_ids = [
            to_id for from_id, *_ in frontier
            for to_id in parents_by_from.get(from_id, ())
            if isinstance(to_id, str) and to_id.startswith("A-")
        ]
        if not candidate_ids:
            break
        parent_origs = {aid: json.loads(text) for aid, text in snapshot.texts(candidate_ids).items()}
        parent_rids = [
            rec["data"]["receipt_id"] for rec in parent_origs.values()
            if rec.get("kind") == "artifact" and rec.get("data", {}).get("role") == "original"
            and isinstance(rec["data"].get("receipt_id"), str)
        ]
        parent_recs = {rid: json.loads(text) for rid, text in snapshot.texts(parent_rids).items()}
        next_frontier = []
        for from_id, head_receipt, head_path, head_audience, published_at in frontier:
            for to_id in parents_by_from.get(from_id, ()):
                parent_orig = parent_origs.get(to_id, {})
                old_rid = parent_orig.get("data", {}).get("receipt_id")
                if not _in_boundary(to_id, parent_orig, parent_recs.get(old_rid, {}), head_audience, engine):
                    continue
                if old_rid not in selected_heads:
                    rank = (distance, -int(head_receipt[1:]), head_path, head_receipt, published_at)
                    if old_rid not in found or rank < found[old_rid]:
                        found[old_rid] = rank
                if to_id not in visited:
                    visited.add(to_id)
                    next_frontier.append((to_id, head_receipt, head_path, head_audience, published_at))
        frontier = next_frontier
        distance += 1
    return [
        {
            "receipt_id": old_rid,
            "superseded_by_receipt": head_receipt,
            "replacement_path": head_path,
            "published_at": published_at,
        }
        for old_rid, (_, _, head_path, head_receipt, published_at)
        in sorted(found.items(), key=lambda item: int(item[0][1:]))
    ]


def superseded(root, config, engine):
    """The bounded supersession rows of ``config``'s selected renditions."""
    selections = config.get("renditions", [])
    if not selections:
        return []
    from tools.catalog import pins
    with pins.snapshot(root, write=False) as snapshot:
        return _superseded(snapshot, selections, engine)


def _rendition_ids(item):
    run = PurePosixPath(item["path"]).parts[-2]
    prefix = "docling" if item["format"] == "docling" else "extract"
    return "A-" + prefix + "-" + run, "R-" + prefix + "-" + run


def _pinned_piece(item, receipts, heads, originals, sidecars, related, engine):
    """One selection's identity JSON from the stored record texts; refuses what the pins contradict."""
    try:
        receipt = heads[item["receipt_id"]]
        original_id = receipt["data"]["artifact_id"]
        original_text = originals[original_id]
        child_id, relation_id = _rendition_ids(item)
        child_text, relation_text = related[child_id], related[relation_id]
    except KeyError:
        engine.fail("Rendition/source registration mismatch: " + item["path"])
    if receipt["kind"] != "receipt":
        engine.fail("Rendition/source registration mismatch: " + item["path"])
    submission = [text for text in sidecars.get(original_id, ())
                  if confidence.is_submission_sidecar(json.loads(text), original_id)
                  and json.loads(text)["data"]["receipt_id"] == item["receipt_id"]]
    _check_pins(item, json.loads(original_text), json.loads(child_text), json.loads(relation_text),
                submission, engine)
    return _piece(item, [receipts[item["receipt_id"]], original_text, child_text, relation_text,
                         *sorted(submission)])


def _piece(item, texts):
    """The identity JSON of one selection: its manifest fields and the SHA-256 of each stored pin text."""
    selection = {key: item[key] for key in ("path", "sha256", "receipt_id", "format")}
    if "review_event_ids" in item:
        selection["review_event_ids"] = item["review_event_ids"]
    return json.dumps({"selection": selection,
                       "pins": [hashlib.sha256(text.encode("utf-8")).hexdigest() for text in texts]},
                      sort_keys=True)


def _check_pins(item, original, child, relation, submission, engine):
    """What the catalog records alone must say for ``item`` to be a registered rendition of its original."""
    data, child_data = original["data"], child["data"]
    relation_data = relation["data"]
    expected_child = {
        "path": item["path"], "sha256": item["sha256"], "parent_id": original["id"],
        "role": "generated-rendition", "presence": "present", "coverage": "indexed",
        "handling_refs": data["handling_refs"], "audience": data["audience"],
    }
    expected_relation = {"from_id": child["id"], "to_id": original["id"], "relation": "rendition-of"}
    if (data["role"] != "original" or data["presence"] != "present" or data["coverage"] == "excluded"
            or any(child_data.get(key) != expected for key, expected in expected_child.items())
            or any(relation_data.get(key) != expected for key, expected in expected_relation.items())):
        engine.fail("Rendition/source registration mismatch: " + item["path"])
    if not engine.original_allowed(data["path"]):
        engine.fail("Original source excluded by current policy")
    if len(submission) > 1:
        engine.fail("Ambiguous submission records for " + original["id"])


class _Work:
    """What checking one selection needs besides the selection: the validated catalog and review state."""

    def __init__(self, root, engine, catalog, snapshot, receipt_records, review_snapshot, no_symlinks):
        self.root, self.engine, self.catalog = root, engine, catalog
        self.snapshot, self.receipt_records, self.review_snapshot = snapshot, receipt_records, review_snapshot
        self.no_symlinks = no_symlinks


def _check_selection(work, item):
    """Check one selection in full; ``(its identity JSON, (item, raw, value, metadata, label))``."""
    root, engine, catalog = work.root, work.engine, work.catalog
    registration = work.snapshot["registrations"][item["receipt_id"]]
    original = registration["artifact"]
    if not engine.original_allowed(original["data"]["path"]):
        engine.fail("Original source excluded by current policy")
    raw = catalog.private_file(work.no_symlinks(root / item["path"])).read_bytes()
    if hashlib.sha256(raw).hexdigest() != item["sha256"]:
        engine.fail("Selected rendition hash changed: " + item["path"])
    value = _load_extraction(item, raw, engine)
    run = PurePosixPath(item["path"]).parts[-2]
    records = work.receipt_records[item["receipt_id"]]
    child, relation = _registered_rendition(item, value, raw, registration, records, run, engine)
    submission = confidence.sidecar_records(records["records"], original["id"])
    source = value["source"]
    original_raw = _read_original(root, source, work.no_symlinks, engine)
    if item["format"] == "text":
        validate_text_mapping(value["payload"], original_raw, engine)
    elif item["format"] == "mhtml":
        validate_mhtml(value["payload"], original_raw, engine)
    identity = {"original": original, "rendition": child, "relationship": relation,
                "source": source, "rendition_sha256": item["sha256"]}
    review = None
    if item["format"] == "docling":
        review = qualification.docling(item, value, identity, work.review_snapshot, engine)
        validate_docling_conversion(value, engine)
    elif "review_event_ids" in item:
        review = qualification.extract(item, value, identity, work.review_snapshot, engine)
    origin = confidence.declared_origin(
        root, records["records"], original,
        lambda path: catalog.private_file(work.no_symlinks(path)), engine)
    inline = _inline(value, raw)
    label = confidence.for_rendition(value, review, origin, inline)
    texts = [catalog.canonical(registration["receipt"]), catalog.canonical(original),
             catalog.canonical(child), catalog.canonical(relation),
             *sorted(catalog.canonical(record) for record in submission)]
    return _piece(item, texts), (item, raw, value, _metadata(item, value, run, review, inline, origin), label)


# Checking selections is independent per selection and CPU-bound, so an identity-only check of many
# selections (``keep`` false) runs them in forked workers that share the validated
# catalog and review state copy-on-write. This is an accept-only fast path: a worker that reports
# anything but success, or any pool failure, discards the parallel result and the caller runs the same
# checks sequentially, which fails with the exact original error.
PARALLEL_MIN = 2000
PARALLEL_WORKERS = 4


def _identity_chunk(bounds):
    """The identity JSON of selections ``bounds[0]:bounds[1]``, or None on any failure."""
    work, selections, stamps = forked.JOB
    try:
        # A worker's stamps travel back with its pieces: the parent never saw these files opened.
        taken = proof_cache.Stamps() if stamps is not None else None
        work.no_symlinks = _checker(work.root, work.engine, taken)
        pieces = ", ".join(_check_selection(work, item)[0] for item in selections[bounds[0]:bounds[1]])
        return pieces, (None if taken is None else (taken.files, taken.dirs, taken.incomplete))
    except Exception:  # whatever it was, the sequential run reproduces and reports it
        return None


def _parallel_identity(work, selections, stamps=None):
    """Each worker's identity JSON of ``selections``, in order, or None to run sequentially.

    With ``stamps`` the workers' stamps are merged into it."""
    outcomes = forked.run((work, selections, stamps), _identity_chunk, len(selections),
                          min(PARALLEL_WORKERS, os.cpu_count() or 1))
    if outcomes is None or any(outcome is None for outcome in outcomes):
        return None
    if stamps is not None:
        for _, taken in outcomes:
            stamps.merge(*taken)
    return [pieces for pieces, _ in outcomes]


def _load_extraction(item, raw, engine):
    """Decode a retained extraction and check its envelope for the selected format."""
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=engine.strict_object)
    if item["format"] == "docling":
        engine.fields(value, ("schema", "run_id", "extractor", "source", "boundary", "conversion"),
                      "Docling extraction")
        engine.fields(value["source"], SOURCE_FIELDS, "Extraction source")
        if value.get("schema") != "docling-rendition-v1":
            engine.fail("Unsupported Docling extraction schema")
        return value
    engine.fields(value, ("schema_version", "run_id", "extractor", "source", "boundary", "payload"),
                  "Extraction")
    engine.fields(value["extractor"], ("version", "sha256"), "Extractor identity")
    engine.fields(value["source"], SOURCE_FIELDS, "Extraction source")
    payload = value["payload"]
    engine.fields(payload, PAYLOAD_FIELDS.get(item["format"], ODT_PAYLOAD_FIELDS), "Extraction payload")
    if (type(value["schema_version"]) is not int
            or not isinstance(payload["warnings"], list)
            or not all(isinstance(warning, str) for warning in payload["warnings"])):
        engine.fail("Unsupported extraction schema or warnings")
    return value


def _registered_rendition(item, value, raw, registration, records, run, engine):
    """Return the catalog rendition record and relation that register exactly these bytes."""
    if records["next_after"] is not None:
        engine.fail("Selected rendition receipt exceeds the bounded catalog lookup")
    by_id = {record["id"]: record for record in records["records"]}
    prefix = "docling" if item["format"] == "docling" else "extract"
    child = by_id.get("A-" + prefix + "-" + run, {})
    relation = by_id.get("R-" + prefix + "-" + run, {})
    original = registration["artifact"]
    data = original["data"]
    source = value["source"]
    expected_source = {
        "receipt_id": item["receipt_id"], "artifact_id": original["id"],
        "source_ids": registration["receipt"]["data"]["source_ids"],
        **{key: data[key] for key in ("path", "sha256", "bytes", "audience", "handling_refs")},
    }
    if item["format"] == "docling":
        schema_matches = value.get("schema") == "docling-rendition-v1"
        format_matches = True
    else:
        schema_matches = value.get("schema_version") == 1
        format_matches = value["payload"]["format"] == item["format"]
    child_data = child.get("data", {})
    expected_child = {
        "path": item["path"], "sha256": item["sha256"], "bytes": len(raw), "parent_id": original["id"],
        "role": "generated-rendition", "presence": "present", "coverage": "indexed",
        "handling_refs": source["handling_refs"], "audience": source["audience"],
    }
    relation_data = relation.get("data", {})
    expected_relation = {"from_id": child.get("id"), "to_id": original["id"], "relation": "rendition-of"}
    if (not schema_matches or value["run_id"] != run
            or not format_matches or source != expected_source
            or data["role"] != "original" or data["presence"] != "present"
            or data["coverage"] == "excluded"
            or any(child_data.get(key) != expected for key, expected in expected_child.items())
            or any(relation_data.get(key) != expected for key, expected in expected_relation.items())):
        engine.fail("Rendition/source registration mismatch: " + item["path"])
    return child, relation


def _read_original(root, source, no_symlinks, engine):
    original_path = no_symlinks(root / engine.relative_name(source["path"]))
    if not original_path.is_file() or original_path.stat().st_size != source["bytes"]:
        engine.fail("Original source missing or changed: " + source["path"])
    with original_path.open("rb") as stream:
        original_raw = stream.read()
    if hashlib.sha256(original_raw).hexdigest() != source["sha256"]:
        engine.fail("Original source missing or changed: " + source["path"])
    return original_raw


def _inline(value, raw):
    """``inline_data.summary`` of the rendition's records, or None: what the index reduces and records."""
    payload = value.get("payload")
    if payload is None or b"data:" not in raw:
        return None
    return inline_data.summary(payload[_RECORD_KEYS[payload["format"]]])


def _metadata(item, value, run, review, inline=None, origin=None):
    payload = value.get("payload")
    docling = item["format"] == "docling"
    metadata = {
        "source": value["source"], "rendition_path": item["path"], "rendition_sha256": item["sha256"],
        "extractor": value["extractor"], "run_id": run,
        "extraction_boundary": value["boundary"],
        "format": item["format"],
        "extraction_scope": payload["scope"] if payload is not None else "Docling conversion envelope",
        "warnings": payload["warnings"] if payload is not None else value["conversion"]["warnings"],
        "selection": SELECTION_NOTES.get(item["format"], ODT_SELECTION_NOTE),
        "citation_contract": DOCLING_CITATION if docling else EXTRACTION_CITATION,
    }
    for key in PAYLOAD_METADATA:
        if payload is not None and key in payload:
            metadata[key] = payload[key]
    if review is not None:
        # The review store's state token changes with every review anywhere in the instance; it is bound
        # by the index's rendition identity, not copied into each document (Kata e284: a document's row
        # then depends only on that document, so an incremental publication equals a clean build).
        metadata["qualification"] = {key: value for key, value in review.items() if key != "review_state"}
    if inline:
        metadata["inline_data"] = inline
    effective = ((origin or {}).get("collector") or {}).get("upstream_effective_at")
    if effective:  # the Collector's own date only; a document without one keeps no date (Kata cmdj)
        metadata["effective"] = {"at": effective, "basis": "collector-effective-at"}
    if docling:
        metadata["confidence"] = value["conversion"]["confidence"]
        metadata["omissions"] = value["conversion"]["omissions"]
    return metadata


def validate_mhtml(payload, source_raw, engine):
    """The stored conversion must equal a fresh strict conversion of the exact original bytes."""
    from tools.extraction import mhtml
    try:
        mhtml.verify(payload, source_raw)
    except mhtml.MhtmlError:
        engine.fail("MIME HTML rendition does not match a fresh conversion of the original")


def validate_text_mapping(payload, source_raw, engine):
    if type(payload["bom_bytes"]) is not int or payload["bom_bytes"] not in {0, 3}:
        engine.fail("Invalid text BOM declaration")
    if (payload["bom_bytes"] == 3) != source_raw.startswith(b"\xef\xbb\xbf"):
        engine.fail("Text BOM declaration does not match original bytes")
    lines = payload["lines"]
    # Exact equality with the canonical split proves field sets, numbering, terminators and that
    # every byte after the BOM is covered by exactly one line slice. Equality alone cannot tell
    # ``1`` from ``True`` or ``1.0``, so the integer fields are also checked by type; a payload that
    # differs is reported by the same checks, in the same order, as before.
    if lines == _canonical_lines(source_raw, payload["bom_bytes"]):
        if any(type(record["line"]) is not int or type(record["byte_start"]) is not int
               or type(record["byte_end"]) is not int for record in lines):
            engine.fail("Invalid text line field types")
    else:
        if any(not isinstance(record, dict) or not isinstance(record.get("text"), str)
               or type(record.get("line")) is not int or type(record.get("terminator")) is not str
               or type(record.get("byte_start")) is not int or type(record.get("byte_end")) is not int
               for record in lines):
            engine.fail("Invalid text line field types")
        engine.fail("Invalid text physical line mapping")
    expected_end = bool(payload["lines"] and payload["lines"][-1]["terminator"] != "none")
    if type(payload["ends_with_terminator"]) is not bool or payload["ends_with_terminator"] != expected_end:
        engine.fail("Invalid text byte mapping or final terminator state")


def _canonical_lines(source_raw, offset):
    """Split decoded bytes after ``offset`` into numbered physical lines with exact byte ranges.

    A physical line ends at CRLF, CR or LF (``bytes.splitlines`` splits on exactly those and keeps
    the terminator); the last line may have none.
    """
    lines = []
    for number, raw_line in enumerate(source_raw[offset:].splitlines(True), 1):
        text = raw_line.decode("utf-8")
        terminator = ("crlf" if text.endswith("\r\n") else "lf" if text.endswith("\n")
                      else "cr" if text.endswith("\r") else "none")
        lines.append({"line": number, "text": text, "terminator": terminator,
                      "byte_start": offset, "byte_end": offset + len(raw_line)})
        offset += len(raw_line)
    return lines


def finite_number(value):
    if type(value) not in {int, float}:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def validate_docling_conversion(value, engine):
    conversion = value.get("conversion")
    engine.fields(conversion, ("schema", "format", "document", "pages", "warnings",
                               "confidence", "omissions"), "Docling conversion")
    if conversion["schema"] != "docling-conversion-v1" or conversion["format"] not in {"pdf", "image"}:
        engine.fail("Unsupported Docling conversion schema or format")
    if (not isinstance(conversion["warnings"], list)
            or not all(isinstance(warning, dict) for warning in conversion["warnings"])):
        engine.fail("Invalid Docling conversion warnings")
    if not isinstance(conversion["confidence"], dict):
        engine.fail("Invalid Docling conversion confidence")
    if (not isinstance(conversion["omissions"], list)
            or not all(isinstance(omission, str) and omission for omission in conversion["omissions"])):
        engine.fail("Invalid Docling conversion omissions")
    return conversion


def docling_record_ranges(raw, name, expected, engine):
    """Locate canonical array objects in one forward scan of retained bytes."""
    marker = ('"' + name + '":[').encode()
    if raw.count(marker) != 1:
        engine.fail("Docling record collection is missing or ambiguous")
    position = raw.find(marker) + len(marker)
    ranges = []
    for item in expected:
        if position >= len(raw) or raw[position] != ord("{"):
            engine.fail("Docling record/range mismatch")
        start = position
        position = _object_end(raw, start)
        exact = json.dumps(item, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False).encode("utf-8")
        if position is None or raw[start:position] != exact:
            engine.fail("Docling record/range mismatch")
        ranges.append((start, position))
        if position < len(raw) and raw[position] == ord(","):
            position += 1
    if position >= len(raw) or raw[position] != ord("]"):
        engine.fail("Docling record collection/range mismatch")
    return ranges


def _object_end(raw, start):
    """Return the offset just past the JSON object opening at ``start``, or None if unclosed."""
    depth = 0
    quoted = escaped = False
    for position in range(start, len(raw)):
        byte = raw[position]
        if escaped:
            escaped = False
        elif quoted:
            escaped = byte == ord("\\")
            quoted = byte != ord('"')
        elif byte == ord('"'):
            quoted = True
        elif byte == ord("{"):
            depth += 1
        elif byte == ord("}"):
            depth -= 1
            if depth == 0:
                return position + 1
    return None


def docling_records(raw, value, engine):
    conversion = validate_docling_conversion(value, engine)
    document = conversion["document"]
    engine.fields(document, ("texts", "tables"), "Docling document", optional=(
        "schema_name", "version", "name", "body", "pages", "pictures", "key_value_items",
        "form_items", "furniture", "groups"))
    unsupported = ("pictures", "key_value_items", "form_items", "furniture", "groups")
    if any(document.get(key) not in (None, [], {}) for key in unsupported):
        engine.fail("Docling document contains unsupported content collections")
    pages = _docling_pages(conversion["pages"], engine)
    collections = {"text": document["texts"], "table": document["tables"]}
    if (any(not isinstance(items, list) for items in collections.values())
            or sum(len(items) for items in collections.values()) > DOCLING_MAX_RECORDS):
        engine.fail("Invalid or excessive Docling record count")
    ranges = {kind: docling_record_ranges(raw, kind + "s", items, engine)
              for kind, items in collections.items()}
    ordinal = 0
    for kind, items in collections.items():
        for index, item in enumerate(items):
            expected_ref = f"#/{kind}s/{index}"
            if (not isinstance(item, dict) or item.get("self_ref") != expected_ref
                    or ("label" in item and not isinstance(item["label"], str))
                    or not isinstance(item.get("prov"), list) or not item["prov"]):
                engine.fail("Invalid Docling record identity or provenance")
            locations = [_docling_location(provenance, pages, engine) for provenance in item["prov"]]
            search_text = _docling_text(item, engine) if kind == "text" else _docling_table_text(item, engine)
            byte_start, byte_end = ranges[kind][index]
            ordinal += 1
            yield {"anchor": kind + "-" + str(index + 1),
                   "title": (item.get("label") or kind).replace("_", " ").title(),
                   "start": ordinal, "end": ordinal, "text": raw[byte_start:byte_end].decode("utf-8"),
                   "search_text": search_text, "parent": None,
                   "source_location": {"json_pointer": f"/conversion/document/{kind}s/{index}",
                                       "byte_start": byte_start, "byte_end": byte_end,
                                       "self_ref": expected_ref, "page_no": locations[0]["page_no"],
                                       "bbox": locations[0]["bbox"], "provenance": locations}}


def _docling_pages(pages, engine):
    """Return the bounded, canonically numbered page inventory keyed by page number."""
    if (not isinstance(pages, list) or not pages or len(pages) > DOCLING_MAX_PAGES
            or any(not isinstance(page, dict) or type(page.get("page_no")) is not int
                   or any(not finite_number(page.get(key)) or page[key] <= 0
                          for key in ("width", "height"))
                   for page in pages)):
        engine.fail("Invalid Docling page inventory")
    for page in pages:
        scaled_width = page["width"] * DOCLING_RENDER_SCALE
        scaled_height = page["height"] * DOCLING_RENDER_SCALE
        if (not finite_number(scaled_width) or not finite_number(scaled_height)
                or math.ceil(scaled_width) * math.ceil(scaled_height) > DOCLING_MAX_PAGE_PIXELS):
            engine.fail("Excessive Docling page geometry")
    if {page["page_no"] for page in pages} != set(range(1, len(pages) + 1)):
        engine.fail("Noncanonical Docling page inventory")
    return {page["page_no"]: page for page in pages}


def _docling_location(provenance, pages, engine):
    """Return one provenance entry's page and in-page bounding box."""
    bbox = provenance.get("bbox", {}) if isinstance(provenance, dict) else {}
    page_no = provenance.get("page_no") if isinstance(provenance, dict) else None
    page = pages.get(page_no) if type(page_no) is int else None
    if (page is None or not isinstance(bbox, dict)
            or set(bbox) != {"l", "t", "r", "b", "coord_origin"}
            or bbox["coord_origin"] not in {"TOPLEFT", "BOTTOMLEFT"}
            or any(not finite_number(bbox[key]) for key in ("l", "t", "r", "b"))
            or not 0 <= bbox["l"] <= bbox["r"] <= page["width"]
            or not 0 <= min(bbox["t"], bbox["b"]) <= max(bbox["t"], bbox["b"]) <= page["height"]):
        engine.fail("Invalid Docling page provenance")
    return {"page_no": provenance["page_no"], "bbox": bbox}


def _docling_text(item, engine):
    if not isinstance(item.get("text"), str) or not item["text"]:
        engine.fail("Invalid Docling text record")
    return item["text"]


def _docling_table_text(item, engine):
    data = item.get("data", {})
    cells = data.get("table_cells") if isinstance(data, dict) else None
    if (type(data.get("num_rows")) is not int or data["num_rows"] <= 0
            or type(data.get("num_cols")) is not int or data["num_cols"] <= 0
            or not isinstance(cells, list)):
        engine.fail("Invalid Docling table structure")
    required = {"text", "start_row_offset_idx", "start_col_offset_idx",
                "end_row_offset_idx", "end_col_offset_idx"}
    if any(not isinstance(cell, dict) or not required <= set(cell)
           or not isinstance(cell["text"], str)
           or any(type(cell[key]) is not int for key in required - {"text"})
           or not (0 <= cell["start_row_offset_idx"] < cell["end_row_offset_idx"] <= data["num_rows"])
           or not (0 <= cell["start_col_offset_idx"] < cell["end_col_offset_idx"] <= data["num_cols"])
           for cell in cells):
        engine.fail("Invalid Docling table cells")
    return " ".join(cell["text"] for cell in cells)


_RECORD_KEYS = {name: "lines" for name in ("gemini-txt", "text", "mhtml", *PAGE_LINE_FORMATS, "converted")}
_RECORD_KEYS["odt"] = "nodes"


def records(raw, value, engine):
    """Return exact on-disk JSON line spans alongside decoded search-only text."""
    if value.get("schema") == "docling-rendition-v1":
        yield from docling_records(raw, value, engine)
        return
    text = raw.decode("utf-8")
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    line_starts, position = [], 0
    for line in lines:
        line_starts.append(position)
        position += len(line)
    payload = value["payload"]
    # Full text/source-byte comparison was performed by inputs() before this
    # record generator receives a selected rendition.
    key = "lines" if payload["format"] in {"gemini-txt", "text", "mhtml", *PAGE_LINE_FORMATS, "converted"} else "nodes"
    if not payload[key]:
        return
    match = re.search(r'^\s*"' + key + r'": \[\s*$', text, re.M)
    if match is None:
        engine.fail("Unsupported extraction serialization: missing record array")
    offset = match.end()
    decoder = json.JSONDecoder(object_pairs_hook=engine.strict_object)
    # Transcript lines inherit the latest timestamp; ODT nodes inherit their XML parent.
    parents = {}
    for index, record in enumerate(payload[key]):
        _check_record(payload["format"], record, index, engine)
        while offset < len(text) and text[offset] in " \t\r\n,":
            offset += 1
        decoded, end = decoder.raw_decode(text, offset)
        if decoded != record:
            engine.fail("Extraction record/range mismatch")
        start_line = bisect_right(line_starts, offset)
        end_line = bisect_right(line_starts, end - 1)
        offset = end
        if payload["format"] == "gemini-txt" and record["section"] != "transcript":
            continue
        anchor, title, search_text, parent, location = _describe_record(
            payload["format"], record, index, parents)
        # Large inline data is not searchable text: the index sees a placeholder (the cited span
        # keeps the original bytes).
        search_text = inline_data.reduce_text(search_text)[0]
        yield {
            "anchor": anchor, "title": title, "start": start_line, "end": end_line,
            "text": "".join(lines[start_line - 1:end_line]), "search_text": search_text,
            "parent": parent, "source_location": location,
        }


def _check_record(format_, record, index, engine):
    if format_ == "gemini-txt":
        engine.fields(record, ("line", "text", "section"), "Transcript line",
                      optional=("speaker_label_as_written", "timestamp_label"))
        if (type(record["line"]) is not int or record["line"] != index + 1
                or record["section"] not in {
                    "unclassified", "generated-notes", "transcript", "transcript-footer"}):
            engine.fail("Invalid transcript line numbering/classification")
    elif format_ == "mhtml":
        engine.fields(record, ("line", "text", "part"), "MIME HTML line")
    elif format_ in PAGE_LINE_FORMATS:
        engine.fields(record, ("line", "page", "text"), "Page line")
        if (type(record["line"]) is not int or record["line"] != index + 1
                or type(record["page"]) is not int or record["page"] < 1):
            engine.fail("Invalid page line numbering")
    elif format_ == "converted":
        engine.fields(record, ("line", "text"), "Converted line")
        if type(record["line"]) is not int or record["line"] != index + 1 or not isinstance(record["text"], str):
            engine.fail("Invalid converted line numbering")
    elif format_ != "text":
        engine.fields(record, ("member", "locator", "tag", "attributes", "text", "tail"),
                      "ODT node", optional=("paragraph_text",))


def _describe_record(format_, record, index, parents):
    """Return anchor, title, search text, parent anchor and source location for one record."""
    if format_ == "gemini-txt":
        anchor = "line-" + str(record["line"])
        parent = None
        if "timestamp_label" in record:
            parents["timestamp"] = anchor
        else:
            parent = parents.get("timestamp")
        title = record.get("speaker_label_as_written", record.get("timestamp_label", "Transcript"))
        return (anchor, title, record["text"], parent,
                {"json_pointer": f"/payload/lines/{index}", "original_line": record["line"],
                 "section": record["section"]})
    if format_ == "mhtml":
        return ("line-" + str(record["line"]), "Line " + str(record["line"]), record["text"], None,
                {"json_pointer": f"/payload/lines/{index}", "converted_line": record["line"],
                 "html_part": record["part"]})
    if format_ in PAGE_LINE_FORMATS:
        return ("line-" + str(record["line"]), f"Page {record['page']} line {record['line']}", record["text"],
                None, {"json_pointer": f"/payload/lines/{index}", "converted_line": record["line"],
                       "page": record["page"]})
    if format_ == "converted":
        return ("line-" + str(record["line"]), "Line " + str(record["line"]), record["text"], None,
                {"json_pointer": f"/payload/lines/{index}", "converted_line": record["line"]})
    if format_ == "text":
        return ("line-" + str(record["line"]), "Line " + str(record["line"]), record["text"], None,
                {"json_pointer": f"/payload/lines/{index}", "original_line": record["line"],
                 "byte_start": record["byte_start"], "byte_end": record["byte_end"],
                 "terminator": record["terminator"]})
    anchor = "node-" + str(index + 1)
    parent_path = re.sub(r"/\{[^}]*\}[^/]+\[\d+\]$", "", record["locator"])
    parent = parents.get((record["member"], parent_path))
    parents[(record["member"], record["locator"])] = anchor
    return (anchor, record["tag"].split("}")[-1], record.get("paragraph_text", record["text"]) + record["tail"],
            parent, {"json_pointer": f"/payload/nodes/{index}", "member": record["member"],
                     "xml_locator": record["locator"]})


def _markdown(value):
    payload = value.get("payload")
    if payload is None:
        return False
    return payload["format"] == "converted" or (
        payload["format"] == "text" and value["source"]["path"].lower().endswith(MARKDOWN_SUFFIXES))


def heading_sections(value, rows, lines):
    """Search sections over the heading spans of a Markdown rendition's line records.

    ``rows`` are the records ``records`` yielded; ``lines`` the physical JSON lines. A span runs from a
    heading (outside fenced code) to the next heading of any level, so it never overlaps another span;
    one longer than ``MAX_HEADING_SECTION_CHARS`` is cut into consecutive whole-record chunks. A span or
    chunk of one record adds nothing over its line record and is skipped. Citations stay exact: each
    section's text is the physical JSON lines its records occupy.
    """
    if not _markdown(value):
        return
    starts, fence = [], None
    for position, row in enumerate(rows):
        line = row["search_text"].rstrip("\r\n")
        match = _FENCE.match(line)
        if fence:
            if match and match[1][0] == fence[0] and len(match[1]) >= fence[1] and not match[2].strip():
                fence = None
            continue
        if match and not (match[1][0] == "`" and "`" in match[2]):
            fence = (match[1][0], len(match[1]))
            continue
        heading = _HEADING.match(line)
        if heading:
            starts.append((position, re.sub(r"[ \t]+#+[ \t]*$", "", heading[2] or "").strip() or "Heading"))
    original = "original_line" if value["payload"]["format"] == "text" else "converted_line"
    for number, (first, title) in enumerate(starts):
        end = starts[number + 1][0] if number + 1 < len(starts) else len(rows)
        chunk, size = [], 0
        for row in rows[first:end] + [None]:
            length = None if row is None else len(row["text"])
            if row is not None and (not chunk or size + length <= MAX_HEADING_SECTION_CHARS):
                chunk.append(row)
                size += length
                continue
            if len(chunk) > 1:
                head, tail = chunk[0], chunk[-1]
                yield {
                    "anchor": "heading-" + head["anchor"].split("-", 1)[1], "title": title,
                    "start": head["start"], "end": tail["end"],
                    "text": "".join(lines[head["start"] - 1:tail["end"]]),
                    "search_text": "".join(item["search_text"] for item in chunk),
                    "source_location": {
                        "json_pointer_start": head["source_location"]["json_pointer"],
                        "json_pointer_end": tail["source_location"]["json_pointer"],
                        original + "_start": head["source_location"][original],
                        original + "_end": tail["source_location"][original],
                    },
                }
            chunk, size = ([row], length) if row is not None else ([], 0)


def store(connection, selected, engine, superseded_rows=()):
    for entry in selected:
        store_document(connection, entry, engine)
    store_superseded(connection, superseded_rows)


def store_document(connection, entry, engine):
    """Insert one verified selection's document, confidence, pin, metadata, sections, aliases, locations and
    full-text rows (a clean build inserts every selection this way; an incremental update, only the changed ones)."""
    item, raw, value, metadata, label, pin, record = entry
    path = item["path"]
    connection.execute("INSERT INTO documents VALUES (?,?,?,?,?)", (
        path, item["sha256"], "machine-rendition-not-independent-evidence", "[]", "{}",
    ))
    connection.execute("INSERT INTO document_confidence VALUES (?,?,?)",
                       (path, label["level"], json.dumps(label, ensure_ascii=False)))
    connection.execute("INSERT INTO document_pins VALUES (?,?)", (path, pin))
    connection.execute("INSERT INTO document_stamps VALUES (?,?)", (path, record))
    connection.execute("INSERT INTO rendition_documents VALUES (?,?)",
                       (path, json.dumps(metadata, ensure_ascii=False)))
    ids = {}
    rows = list(records(raw, value, engine))
    lines = raw.decode("utf-8").split("\n") if _markdown(value) else None
    lines = lines and [part + "\n" for part in lines[:-1]] + ([lines[-1]] if lines[-1] else [])
    spans = [dict(item, kind="rendition-heading", parent=None) for item in heading_sections(value, rows, lines)]
    for record in rows + spans:
        locator = path + "#" + record["anchor"]
        cursor = connection.execute(
            "INSERT INTO sections (path,locator,title,kind,line_start,line_end,parent_id,"
            "lead_end,text,lead_text,table_header) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (path, locator, record["title"], record.get("kind", "extraction-record"), record["start"],
             record["end"], ids.get(record["parent"]), record["end"], record["text"], record["text"], "null"),
        )
        ids[record["anchor"]] = cursor.lastrowid
        connection.execute("INSERT INTO aliases VALUES (?,?)", (locator, cursor.lastrowid))
        connection.execute("INSERT INTO rendition_locations VALUES (?,?)",
                           (locator, json.dumps(record["source_location"], ensure_ascii=False)))
        connection.execute("INSERT INTO search_fts(rowid,title,text) VALUES (?,?,?)",
                           (cursor.lastrowid, record["title"], record["search_text"]))
    if not ids:
        engine.fail("Selected rendition has no retrievable records: " + path)


SUPERSEDED_INSERT = ("INSERT INTO superseded_receipts (receipt_id, superseded_by_receipt, replacement_path, "
                     "published_at) VALUES (?,?,?,?)")


def store_superseded(connection, superseded_rows):
    for row in superseded_rows:
        connection.execute(SUPERSEDED_INSERT, (
            row["receipt_id"], row["superseded_by_receipt"], row["replacement_path"], row["published_at"]))


def remove_documents(connection, paths):
    """Delete every row of the documents at ``paths`` (children first), as an incremental update drops a
    changed or deselected rendition; touches only those documents' rows."""
    for path in paths:
        connection.execute("DELETE FROM search_fts WHERE rowid IN (SELECT id FROM sections WHERE path=?)", (path,))
        connection.execute("DELETE FROM rendition_locations WHERE locator IN "
                           "(SELECT locator FROM sections WHERE path=?)", (path,))
        connection.execute("DELETE FROM aliases WHERE section_id IN (SELECT id FROM sections WHERE path=?)", (path,))
        connection.execute("DELETE FROM sections WHERE path=?", (path,))
        for table in ("document_stamps", "document_pins", "rendition_documents", "document_confidence", "documents"):
            connection.execute(f"DELETE FROM {table} WHERE path=?", (path,))


def plan_superseded(connection, rows, dropped):
    """``(keys to delete, rows to insert)`` that bring ``superseded_receipts`` to ``rows`` writing only the
    differences; a held row naming a document in ``dropped`` is deleted first (its foreign key)."""
    wanted = {row["receipt_id"]: (row["superseded_by_receipt"], row["replacement_path"], row["published_at"])
              for row in rows}
    held = {row[0]: tuple(row[1:]) for row in connection.execute(
        "SELECT receipt_id,superseded_by_receipt,replacement_path,published_at FROM superseded_receipts")}
    drop = [key for key, value in held.items() if wanted.get(key) != value or value[1] in dropped]
    add = [(key, *wanted[key]) for key in wanted if key not in held or key in drop]
    return drop, add
