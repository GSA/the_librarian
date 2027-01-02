#!/usr/bin/env python3
"""Local, derived Markdown retrieval. No source writes or remote access."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import importlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import types
from urllib.parse import quote, unquote
import uuid

from tools import policy
from tools.context_index import anchors as anchors_grammar, confidence, flags as integrity_flags, proof_cache, renditions


SCHEMA = 1
APPLICATION_ID = 0x4C435458
SUPERSEDED_APPLICATION_ID = 0x46435458
NOTICE = (
    "Local retrieval for already-authorized local users only. This label is "
    "not access authorization, release permission, verification, or operational acceptance. "
    "Roles are retrieval routing labels, not review or acceptance assessments."
)
DISCOVERY = (
    "Discovery only: excerpts are incomplete, not qualified answers or verified "
    "facts. Use get on a locator for exact text and required context."
)
ABSENCE = {
    "absent-corpus": "No query term appears in the searched scope. This reports what has not been "
                     "collected and indexed; it is not evidence that the subject does not exist.",
    "absent-partial": "Some query terms do not appear in the searched scope. Coverage is partial; "
                      "this is not evidence about the missing subject matter.",
    "present-uncombined": "Every query term appears in the searched scope, but no indexed section "
                          "contains them together. This is a retrieval or selection limit, not an "
                          "absence of collected material.",
}
ANCHOR = re.compile(r'<a\s+id=["\']([^"\']+)["\']\s*>\s*</a>', re.I)
HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?)|[ \t]*)$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
REFERENCE = re.compile(r"^ {0,3}\[([^\]]+)\]:\s*(?:<([^>]+)>|(\S+))", re.M)


class IndexError_(Exception):
    """An explicit input, freshness, storage, or retrieval failure."""


def fail(message):
    raise IndexError_(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def engine_fingerprint():
    return digest(b"\0".join(path.read_bytes() for path in (
        Path(__file__), no_symlinks(Path(__file__).with_name("compact_records.py")),
        no_symlinks(Path(__file__).with_name("renditions.py")),
        no_symlinks(Path(__file__).with_name("qualification.py")),
        no_symlinks(Path(__file__).with_name("packets.py")),
        no_symlinks(Path(__file__).with_name("conflicts.py")),
        no_symlinks(Path(__file__).with_name("confidence.py")),
        no_symlinks(Path(__file__).with_name("inline_data.py")),
        no_symlinks(Path(__file__).with_name("anchors.py")),
        no_symlinks(Path(policy.__file__)),
    )))


def no_symlinks(path):
    path = Path(os.path.abspath(path))
    for part in (path, *path.parents):
        if part.is_symlink():
            fail(f"Symlinks are not allowed: {part}")
    return path


def relative_name(value):
    if not isinstance(value, str) or not value or "\\" in value or "\0" in value:
        fail(f"Invalid root-relative path: {value!r}")
    parsed = PurePosixPath(value)
    if parsed.is_absolute() or any(p in ("", ".", "..") for p in value.split("/")):
        fail(f"Invalid root-relative path: {value!r}")
    return value


def eligible(path, root=None):
    return isinstance(path, str) and path.endswith(".md") and policy.allowed(path, "markdown_roots", root)


def source_path(root, name):
    relative_name(name)
    if not eligible(name, root):
        fail(f"Forbidden source path (not a maintained Markdown home): {name}")
    path = no_symlinks(root / name)
    if not path.is_file():
        fail(f"Missing or non-regular source: {name}")
    return path


def canonical_locator(value, root=None):
    if not isinstance(value, str):
        fail("A locator must be a string")
    path, separator, fragment = value.partition("#")
    relative_name(path)
    if not eligible(path, root) and not renditions.eligible(path, root):
        fail(f"Forbidden locator path: {path}")
    fragment = unquote(fragment)
    if any(c in fragment for c in ("\\0", "\\n", "\\r")):
        fail("Invalid locator fragment")
    return path + ("#" + fragment if separator and fragment else "")


def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            fail(f"Duplicate JSON field: {key}")
        result[key] = value
    return result


def fields(value, expected, description, optional=()):
    if (not isinstance(value, dict) or not set(expected) <= set(value)
            or set(value) - set(expected) - set(optional)):
        suffix = f"; optional: {', '.join(optional)}" if optional else ""
        fail(f"{description} must contain exactly these fields: {', '.join(expected)}{suffix}")


def overlay_store(module, label):
    """The read-time overlay store ``tools.review_events.<module>``; ``label`` names it in refusals."""
    try:
        return importlib.import_module(f"tools.review_events.{module}")
    except ImportError as error:
        fail(f"{label} store unavailable; install ./tools/context-mcp: {error}")


def read_overlay(module, label, root):
    """The validated snapshot of an overlay store, or None without one; an invalid store refuses the read."""
    store = overlay_store(module, label)
    try:
        return store.read(root if root is not None else store.contract.ROOT)
    except store.contract.ReviewError as error:
        fail(f"{label} store failed validation; no result returned: {error}")


def load_event_reader():
    try:
        from tools.review_events import event_reader
    except ImportError as error:
        fail(f"Event reader unavailable; install ./tools/context-mcp: {error}")
    return event_reader


def load_catalog():
    try:
        from tools.catalog import catalog_store
    except ImportError as error:
        fail(f"Catalog reader unavailable: {error}")
    return catalog_store


def load_compaction():
    path = no_symlinks(Path(__file__).with_name("compact_records.py"))
    raw = path.read_bytes()
    module = types.ModuleType("_context_index_compact_records")
    module.__file__ = str(path)
    exec(compile(raw, str(path), "exec"), module.__dict__)
    if path.read_bytes() != raw:
        fail("Compaction code changed during load; retry")
    return module


def original_allowed(path, root=None, settings=None):
    """``settings`` is a policy the caller already loaded for ``root``; omitted, it is read now."""
    if settings is None:
        return isinstance(path, str) and policy.allowed(path, "original_roots", root)
    return isinstance(path, str) and policy.allowed_in(settings, path, "original_roots")


def rendition_api(root=None):
    api = {
        name: globals()[name] for name in (
            "fail", "fields", "IndexError_", "validate_context", "no_symlinks", "relative_name", "digest",
            "load_catalog", "load_event_reader", "strict_object", "eligible", "canonical_locator", "original_allowed",
        )
    }
    if root is not None:
        loaded = []

        def settings():
            # The instance policy is read once per API object (one operation), not once per selection.
            if not loaded:
                loaded.append(policy.for_root(root)[0])
            return loaded[0]
        api["eligible"] = lambda p: eligible(p, root)
        api["canonical_locator"] = lambda v: canonical_locator(v, root)
        api["original_allowed"] = lambda p: original_allowed(p, root, settings())
        api["validate_context"] = lambda c: validate_context(c, root)
    return types.SimpleNamespace(**api)


_MANIFESTS = {}  # {(manifest sha256, root, policy hash): validated manifest as JSON text}


def load_manifest(path, root=None):
    """The validated manifest and its SHA-256. A manifest of tens of thousands of selections is validated
    once per distinct (bytes, instance root, policy) in a process; a later load of the same bytes under the
    same policy returns a fresh copy of that validated result (Kata e284: one publication loads it ~20 times)."""
    path = no_symlinks(path)
    raw = path.read_bytes()
    try:
        key = (digest(raw), str(root), policy.for_root(root)[1]) if root is not None else None
    except ValueError:
        key = None
    kept = _MANIFESTS.get(key) if key is not None else None
    if kept is not None:
        return json.loads(kept), key[0]
    config = _validated_manifest(raw, root)
    if key is not None and len(raw) > 1024 * 1024:  # only the large ones are worth keeping
        if len(_MANIFESTS) >= 4:
            _MANIFESTS.clear()
        _MANIFESTS[key] = json.dumps(config)
    return config, digest(raw)


def _validated_manifest(raw, root):
    config = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_object)
    fields(config, ("schema_version", "audience", "documents", "context_rules"),
           "Manifest", optional=("renditions",))
    renditions.validate(config, rendition_api(root), root=root)
    if type(config["schema_version"]) is not int or config["schema_version"] != SCHEMA:
        fail(f"Unsupported manifest schema_version; expected {SCHEMA}")
    expected_audience = policy.for_root(root)[0]["audience"]
    if config["audience"] != expected_audience:
        fail(f"Manifest audience must be {expected_audience!r}")
    if not isinstance(config["documents"], list):
        fail("Manifest documents must be a list (empty is supported)")
    seen = set()
    for document in config["documents"]:
        fields(document, ("path", "role", "context"), "Document")
        name = relative_name(document["path"])
        if not eligible(name, root):
            fail(f"Forbidden source path: {name}")
        if name in seen:
            fail(f"Duplicate document: {name}")
        seen.add(name)
        if not isinstance(document["role"], str) or not document["role"].strip():
            fail(f"Document role must be a nonempty string: {name}")
        validate_context(document["context"], root=root)
    if not isinstance(config["context_rules"], dict):
        fail("context_rules must be an object")
    normalized = {}
    for locator, contexts in config["context_rules"].items():
        locator = canonical_locator(locator, root)
        if locator in normalized:
            fail(f"Duplicate normalized context rule: {locator}")
        validate_context(contexts, root=root)
        normalized[locator] = contexts
    config["context_rules"] = normalized
    return config


def validate_context(context, root=None):
    if not isinstance(context, list):
        fail("Context must be a list of locators")
    for locator in context:
        canonical_locator(locator, root)


def visible_lines(lines):
    """Retain line positions while excluding fenced code from structure/link parsing."""
    result = []
    fence = None
    for line in lines:
        match = FENCE.match(line.rstrip("\r\n"))
        if fence:
            result.append("")
            if match and match[1][0] == fence[0] and len(match[1]) >= fence[1] and not match[2].strip():
                fence = None
        elif match and not (match[1][0] == "`" and "`" in match[2]):
            fence = (match[1][0], len(match[1]))
            result.append("")
        else:
            result.append(line)
    return result


def preamble_nodes(text, lines, skipped, nodes, taken):
    """One ``preamble`` section per citable span of the text a document has before its first heading (Kata a2kx).

    The grammar (``anchors.fallback_anchors``) cites each non-blank line ``page-<n>`` (a paged rendition whose
    envelope names the page) or ``line-<n>``; every line of a page is one ``page-<n>`` section and every other
    line its own ``line-<n>`` section. Lines an anchored entry or table row before the first heading owns, and
    the anchor lines of that heading, stay with their section and are not offered again (a span's text omits
    them). An anchor another section already has (a heading titled ``Line 3``) is not offered: the existing name
    keeps its meaning. ``line-<n>`` counts ``\\n`` lines of the body after the envelope, as the grammar does,
    whatever else ``splitlines`` separates."""
    stop = next((node["start"] for node in nodes[1:] if node["kind"] == "heading"), len(lines))
    owned = {number for node in nodes[1:] if node["kind"] != "heading"
             for number in range(node["start"], min(node["end"], stop))}
    named = {item["line"]: item["anchor_id"] for item in anchors_grammar.fallback_anchors(text)}
    spans, number = {}, 1
    for position in range(skipped, stop):
        anchor = named.get(number)
        if anchor and lines[position].strip() and position not in owned:
            spans.setdefault(anchor, []).append(position)
        number += lines[position].count("\n")
    built = []
    for anchor, positions in sorted(spans.items(), key=lambda item: item[1][0]):
        if anchor in taken:
            continue
        first, last = positions[0], positions[-1]
        body = "".join(lines[position] for position in range(first, last + 1) if position not in owned)
        # No parent: a preamble span is cited for itself; as a child it would pull the whole lead-in back in as
        # ancestor context and list itself in ``outline``, which lists headings.
        built.append({"anchor": anchor, "aliases": [], "title": anchor.replace("-", " ").capitalize(),
                      "start": first, "end": last + 1, "level": 1, "parent": None, "kind": "preamble",
                      "lead_end": last + 1, "text": body, "lead_text": body, "table_header": None})
    return built


def parse_document(path, text):
    """Sections of one Markdown document. A heading's anchor and leaf alias follow the shared grammar
    (``tools.context_index.anchors``, docbank-section-anchor/v1). The flat numbered slugs earlier indexes gave
    headings (``notes-1`` for the second ``Notes`` of a document) are retired: a name is a current anchor, a
    current leaf alias or an explicit ``<a id>`` anchor, or it is not indexed. Text before the first heading is
    indexed as ``preamble`` sections cited ``page-<n>`` or ``line-<n>`` (``preamble_nodes``); the document node
    keeps the whole lead-in, so a query spanning several lines still finds the document."""
    lines = text.splitlines(keepends=True)
    visible = visible_lines(lines)
    envelope = anchors_grammar.envelope_length(text.encode("utf-8"))
    skipped = text.encode("utf-8")[:envelope].count(b"\n")
    found = anchors_grammar.scan_lines(lines[skipped:])
    for heading in found:
        heading["first"] += skipped
        heading["last"] += skipped
    assigned = anchors_grammar.assign([(heading["level"], heading["plain"]) for heading in found])
    heading_at = {heading["first"]: number for number, heading in enumerate(found)}
    heading_titles = {number: heading["source"] for number, heading in enumerate(found)}
    resume = 0
    nodes = [{
        "anchor": "", "aliases": [], "title": path, "start": 0,
        "end": len(lines), "level": 0, "parent": None, "kind": "document",
    }]
    heading_stack = [0]
    pending = []
    derived = {}

    def add(anchor, aliases, title, start, level, kind, parent):
        nodes.append({
            "anchor": anchor, "aliases": aliases, "title": title, "start": start,
            "end": len(lines), "level": level, "parent": parent, "kind": kind,
        })
        return len(nodes) - 1

    def flush():
        if pending:
            start = pending[0][0]
            aliases = [anchor for _, anchors in pending for anchor in anchors]
            for position in range(len(heading_stack) - 1, 0, -1):
                if nodes[heading_stack[position]]["kind"] == "entry":
                    del heading_stack[position:]
                    break
            entry = add(aliases[0], aliases[1:], aliases[0], start,
                        nodes[heading_stack[-1]]["level"] + 1, "entry", heading_stack[-1])
            heading_stack.append(entry)
            pending.clear()

    for number, line in enumerate(visible):
        if number < resume:
            continue
        if not line and lines[number].strip():
            flush()
        stripped = line.strip()
        anchors = ANCHOR.findall(line)
        standalone = bool(anchors) and not ANCHOR.sub("", stripped).strip()
        if standalone and number not in heading_at:
            pending.append((number, anchors))
            continue
        if number in heading_at:
            which = heading_at[number]
            heading = found[which]
            level = heading["level"]
            resume = heading["last"] + 1
            aliases = [a for _, group in pending for a in group] + ANCHOR.findall("".join(
                visible[heading["first"]:heading["last"] + 1]))
            start = pending[0][0] if pending else number
            pending.clear()
            while len(heading_stack) > 1 and nodes[heading_stack[-1]]["level"] >= level:
                heading_stack.pop()
            node_id = add(assigned[which]["anchor_id"], aliases, heading_titles[which], start, level, "heading",
                          heading_stack[-1])
            derived[node_id] = assigned[which]["alias"]
            heading_stack.append(node_id)
        elif stripped:
            flush()
            if anchors:
                kind = "table-row" if stripped.startswith("|") else "entry"
                add(anchors[0], anchors[1:], anchors[0], number,
                    nodes[heading_stack[-1]]["level"] + 1, kind, heading_stack[-1])
    flush()
    for index, node in enumerate(nodes[1:], 1):
        if node["kind"] == "table-row":
            node["end"] = node["start"] + 1
        else:
            for following in nodes[index + 1:]:
                if following["level"] <= node["level"]:
                    node["end"] = following["start"]
                    break
        children = [
            child["start"] for child in nodes[index + 1:]
            if child["start"] < node["end"] and child["parent"] == index
        ]
        node["lead_end"] = min(children, default=node["end"])
    nodes[0]["lead_end"] = nodes[1]["start"] if len(nodes) > 1 else len(lines)
    # A title heading's introduction is document context even for a later H1.
    introduction = []
    if nodes[0]["lead_end"]:
        introduction.append((0, nodes[0]["lead_end"]))
    if len(nodes) > 1 and nodes[1]["kind"] == "heading":
        introduction.append((nodes[1]["start"], nodes[1]["lead_end"]))
    aliases = {}
    for index, node in enumerate(nodes):
        for anchor in [node["anchor"], *node["aliases"]]:
            if anchor in aliases and aliases[anchor] != index:
                fail(f"Ambiguous duplicate anchor in {path}: #{anchor}")
            aliases[anchor] = index
    # A leaf alias is offered only where it names nothing else: it never takes a name from an anchor or an
    # explicit alias (the grammar already omits a leaf that is another section's anchor).
    for index, name in derived.items():
        if name and aliases.setdefault(name, index) == index and name not in nodes[index]["aliases"]:
            nodes[index]["aliases"].append(name)
    for index, node in enumerate(nodes):
        node["text"] = "".join(lines[node["start"]:node["end"]])
        node["lead_text"] = "".join(lines[node["start"]:node["lead_end"]])
        node["table_header"] = None
        if node["kind"] == "table-row":
            top = node["start"]
            while top > 0 and visible[top - 1].lstrip().startswith("|"):
                top -= 1
            if top + 1 < node["start"] and re.match(r"^\s*\|[\s:|\-]+\|\s*$", visible[top + 1]):
                node["table_header"] = (top, top + 2, "".join(lines[top:top + 2]))
    for node in preamble_nodes(text, lines, skipped, nodes, aliases):
        aliases[node["anchor"]] = len(nodes)
        nodes.append(node)
    return nodes, aliases, introduction, lines


def validate_db_path(root, value):
    path = Path(value)
    if not path.is_absolute():
        path = root / path
    path = no_symlinks(path)
    if path.suffix != ".sqlite3":
        fail("Database output must have a .sqlite3 suffix")
    try:
        path.relative_to(root)
    except ValueError:
        fail("Database must be inside the specified corpus root")
    if path.exists() and not path.is_file():
        fail(f"Database path is not a regular file: {path}")
    return path


def recover_journal(path):
    """Roll back a hot rollback journal an interrupted in-place publication left beside ``path``.

    A read-only connection cannot recover one, so it would fail until the next publication. When no
    publisher holds the publication lock, a writable open rolls the interrupted transaction back, which
    restores the last published generation exactly; with a live publisher nothing is touched."""
    if not os.path.lexists(str(path) + "-journal"):
        return
    try:
        import fcntl
        descriptor = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_NOFOLLOW)
    except (ImportError, OSError):
        return
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        roll_back_journal(path)
    finally:
        os.close(descriptor)


def roll_back_journal(path):
    """Roll back the hot journal beside ``path``. Only the holder of the publication lock may call this: a
    second descriptor on the lock file cannot take it from its own process, so a publisher recovers here
    rather than through ``recover_journal``."""
    if not path.is_file() or not os.path.lexists(str(path) + "-journal"):
        return
    try:
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("SELECT count(*) FROM sqlite_master").fetchall()
    except sqlite3.Error:
        pass


def readonly(path):
    """The index read-only, holding one snapshot until it is closed, so an in-place publication that
    commits meanwhile never shows this reader a mix of two generations (it waits, or falls back)."""
    if not path.is_file():
        fail(f"Index missing: {path}; run build")
    recover_journal(path)
    connection = sqlite3.connect(f"file:{quote(str(path), safe='/')}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN")
        application_id = connection.execute("PRAGMA application_id").fetchone()[0]
        if application_id == SUPERSEDED_APPLICATION_ID:
            fail("Superseded FCTX index identity; explicit migration or re-initialization is required")
        if application_id != APPLICATION_ID:
            fail(f"Refusing non-index database: {path}")
        if connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA:
            fail(f"Unsupported index database schema: {path}")
        connection.execute("SELECT key, value FROM metadata LIMIT 1").fetchall()
    except Exception:
        connection.close()
        raise
    return connection


def incremental_identity(root, config, db, review_snapshot, stamps):
    """The rendition identity of ``config`` verifying only what differs from the published index at ``db``
    (``renditions.delta_inputs``), or None when the index cannot be updated in place."""
    try:
        published, recorded = incremental_base(root, config, db)
        return renditions.delta_inputs(root, config, rendition_api(root), published, recorded,
                                       review_snapshot, stamps=stamps).identity
    except renditions.NotIncremental:
        return None


def metadata_expected(root, manifest_hash, config=None, rendition_identity=None, review_snapshot=None,
                      *, pinned=False, cache_db=None, incremental_db=None):
    """The metadata a fresh index carries.

    The rendition identity is by default verified in full (every selected file opened and re-hashed:
    publication). With ``pinned`` it comes from the catalog and review-event pins alone, opening no
    selected file (a reader's freshness check; ``renditions.pinned_identity``); with ``cache_db`` (an
    index path) a pinned identity is reused while the stores it was read from are unchanged.
    """
    try:
        corpus_root = policy.logical_corpus_root(root)
        settings = policy.for_root(root)[0]
        policy_fp = policy.fingerprint(root)
    except ValueError as error:
        fail(str(error))
    if rendition_identity is None:
        if pinned:
            def compute():
                return renditions.pinned_identity(root, config or {}, rendition_api(root),
                                                  review_snapshot=review_snapshot)
            rendition_identity = (compute() if cache_db is None
                                  else proof_cache.identity(root, config or {}, cache_db, compute))
        else:
            def verify(stamps):
                # With the published index named, verify only what differs from it (Kata e284); any doubt
                # is the full verification of every selected file, as before.
                found = (incremental_identity(root, config or {}, incremental_db, review_snapshot, stamps)
                         if incremental_db is not None and config and config.get("renditions") else None)
                if found is not None:
                    return found
                stamps.__init__()  # whatever the attempt stamped is not a full verification's
                return renditions.inputs(root, config or {}, rendition_api(root), review_snapshot=review_snapshot,
                                         keep=False, stamps=stamps)[1]
            rendition_identity = proof_cache.verified(root, config or {}, verify,
                                                      bypass=review_snapshot is not None)
    return {
        "schema_version": str(SCHEMA), "engine_fingerprint": engine_fingerprint(),
        "manifest_hash": manifest_hash, "corpus_root": corpus_root,
        "audience": settings["audience"], "policy_hash": policy_fp,
        "rendition_identity": rendition_identity,
    }


def get_section(connection, locator, root=None):
    locator = canonical_locator(locator, root)
    row = connection.execute(
        "SELECT s.* FROM aliases a JOIN sections s ON s.id=a.section_id WHERE a.locator=?",
        (locator,),
    ).fetchone()
    if row is None:
        fail(f"Locator not indexed: {locator}; use search or select a manifest-listed section")
    return row


def validate_contexts(connection, config, root=None, paths=None):
    """Every context locator of the selection resolves; with ``paths`` only those renditions' (the
    maintained documents they point at are unchanged in an in-place update, and checked in full)."""
    for document in [*config["documents"], *(item for item in config.get("renditions", [])
                                              if paths is None or item["path"] in paths)]:
        for locator in document["context"]:
            get_section(connection, locator, root)
    for locator, contexts in config["context_rules"].items():
        get_section(connection, locator, root)
        for companion in contexts:
            get_section(connection, companion, root)


DDL = """
CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE documents (
    path TEXT PRIMARY KEY, hash TEXT NOT NULL, role TEXT NOT NULL,
    introduction TEXT NOT NULL, reference_definitions TEXT NOT NULL
);
CREATE TABLE sections (
    id INTEGER PRIMARY KEY, path TEXT NOT NULL REFERENCES documents(path),
    locator TEXT NOT NULL UNIQUE, title TEXT NOT NULL, kind TEXT NOT NULL,
    line_start INTEGER NOT NULL, line_end INTEGER NOT NULL,
    parent_id INTEGER REFERENCES sections(id), lead_end INTEGER NOT NULL,
    text TEXT NOT NULL, lead_text TEXT NOT NULL, table_header TEXT
);
CREATE TABLE aliases (locator TEXT PRIMARY KEY, section_id INTEGER REFERENCES sections(id));
CREATE TABLE rendition_documents (path TEXT PRIMARY KEY REFERENCES documents(path), payload TEXT NOT NULL);
CREATE TABLE document_pins (path TEXT PRIMARY KEY REFERENCES documents(path), pin TEXT NOT NULL);
CREATE TABLE document_stamps (path TEXT PRIMARY KEY REFERENCES documents(path), stamps TEXT NOT NULL);
CREATE TABLE published_selection (config TEXT NOT NULL);
CREATE TABLE rendition_locations (locator TEXT PRIMARY KEY REFERENCES sections(locator), payload TEXT NOT NULL);
CREATE TABLE document_confidence (
    path TEXT PRIMARY KEY REFERENCES documents(path),
    level TEXT NOT NULL CHECK (level IN ('normal', 'low')), label TEXT NOT NULL
);
CREATE TABLE superseded_receipts (
    receipt_id TEXT PRIMARY KEY,
    superseded_by_receipt TEXT NOT NULL,
    replacement_path TEXT NOT NULL REFERENCES documents(path),
    published_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE search_fts USING fts5(title, text, tokenize='unicode61');
"""


def snapshot_hashes(root, config):
    return {
        document["path"]: digest(source_path(root, document["path"]).read_bytes())
        for document in config["documents"]
    }


@contextmanager
def publication_lock(db):
    try:
        import fcntl
    except ImportError:
        fail("Index publication requires POSIX flock; build on a supported local host")
    db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = no_symlinks(db.with_name(db.name + ".lock"))
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fail("Another build holds this database's publication lock; retry after it finishes")
        roll_back_journal(db)  # an earlier publisher killed mid-transaction; readers cannot recover it for us
        yield
    finally:
        os.close(descriptor)


FULL_BUILD = "LIBRARIAN_FULL_BUILD"  # set to 1 to publish with a clean build only (the escape hatch)
FRAGMENTED = 0.25  # free pages beyond this share of the file make the next publication a clean build
LOCK_WAIT = 20  # seconds an in-place publication waits for readers to leave before it falls back


def build(root, manifest, db, config, manifest_hash, *, publication_guard=None, clean=False):
    """Publish the index: update the published one in place when only some selections changed, else build a
    clean one beside it and swap it in. ``publication`` in the result says which, why not, and how much was
    written. Both paths verify the same inputs and refuse the same changes (Kata e284; docs/design/incremental-publication.md)."""
    review_snapshot = (load_event_reader().read_snapshot(root, full=True)
                       if any(item["format"] == "docling" for item in config.get("renditions", []))
                       else None)
    computation = proof_cache.Computation(root, config)
    fallback = "clean build requested" if clean or os.environ.get(FULL_BUILD) == "1" else None
    if fallback is None:
        try:
            return _update_in_place(root, manifest, db, config, manifest_hash, review_snapshot, publication_guard)
        except renditions.NotIncremental as error:
            fallback = str(error)
    return _clean_build(root, manifest, db, config, manifest_hash, review_snapshot, computation,
                        publication_guard, fallback)


def incremental_base(root, config, db):
    """``(published selection, {path: (pin, stamps)})`` of the published index when it can be updated in
    place for ``config``, else ``renditions.NotIncremental`` with the reason (the visible fallback).

    Only the selected renditions may differ. A changed engine, schema, policy, audience or corpus root, a
    changed maintained document or context rule, a missing or fragmented index, or one built before
    per-document stamps existed is a clean build."""
    fall = renditions.NotIncremental
    if not db.is_file():
        raise fall("no published index")
    try:
        connection = readonly(db)
    except (IndexError_, sqlite3.Error) as error:
        raise fall("published index unreadable: " + str(error)[:120]) from error
    with closing(connection):
        missing = schema_reasons(connection) or ([] if has_table(connection, "document_stamps")
                                                   else ["document stamps missing"])
        if missing:
            raise fall(missing[0])
        pages = connection.execute("PRAGMA page_count").fetchone()[0]
        if pages and connection.execute("PRAGMA freelist_count").fetchone()[0] / pages > FRAGMENTED:
            raise fall("published index fragmented")
        actual = dict(connection.execute("SELECT key,value FROM metadata"))
        expected = metadata_expected(root, "", config, rendition_identity="")
        for key in expected:
            if key not in ("manifest_hash", "rendition_identity") and actual.get(key) != expected[key]:
                raise fall(f"{key} changed")
        row = connection.execute("SELECT config FROM published_selection").fetchone()
        published = json.loads(row[0]) if row else None
        if published is None:
            raise fall("published selection missing")
        rest = lambda value: {key: item for key, item in value.items() if key != "renditions"}
        if rest(published) != rest(config):
            raise fall("maintained documents or context rules changed")
        stored = dict(connection.execute(
            "SELECT path,hash FROM documents WHERE path NOT IN (SELECT path FROM rendition_documents)"))
        if stored != snapshot_hashes(root, config):
            raise fall("maintained document changed")
        recorded = {path: (pin, stamps) for path, pin, stamps in connection.execute(
            "SELECT p.path,p.pin,s.stamps FROM document_pins p JOIN document_stamps s ON s.path=p.path")}
    return published, recorded


def _update_in_place(root, manifest, db, config, manifest_hash, review_snapshot, publication_guard):
    """Replace only the changed documents' rows of the published index in one transaction.

    The transaction commits through SQLite's rollback journal, so it is atomic and durable: readers see the
    previous generation until the commit and the new one after it, and an interruption leaves a journal that
    the next open rolls back (``recover_journal``). Everything the clean build checks before it swaps is
    checked before this commits; a failed check rolls back and leaves the last good generation published."""
    api = rendition_api(root)
    published, recorded = incremental_base(root, config, db)
    verification = proof_cache.Computation(root, config, "verified")
    stamps = proof_cache.Stamps()
    try:
        delta = renditions.delta_inputs(root, config, api, published, recorded, review_snapshot, stamps=stamps)
    except (IndexError_, ValueError, OSError):
        refuse_changed_files(root, config)
        raise
    proof_cache.remember(verification, delta.identity, stamps)
    expected = metadata_expected(root, manifest_hash, config, delta.identity, review_snapshot)
    hashes = snapshot_hashes(root, config)
    selection = json.dumps(config, sort_keys=True)
    dropped = {*delta.removed, *delta.changed}
    counts = {"documents_written": len(delta.kept), "documents_removed": len(delta.removed),
              "documents_unchanged": delta.unchanged}
    no_symlinks(db)
    connection = sqlite3.connect(db, timeout=LOCK_WAIT, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA cache_size=-262144")  # a spill needs the exclusive lock readers can hold
        connection.execute("BEGIN IMMEDIATE")
        actual = dict(connection.execute("SELECT key,value FROM metadata"))
        if (connection.execute("SELECT config FROM published_selection").fetchone()[0] != json.dumps(published, sort_keys=True)):
            raise renditions.NotIncremental("published selection changed while updating")
        drop, add = renditions.plan_superseded(connection, delta.superseded, dropped)
        unchanged = (not dropped and not delta.kept and not drop and not add
                     and json.dumps(published, sort_keys=True) == selection
                     and all(actual.get(key) == value for key, value in expected.items()))
        if unchanged:
            connection.execute("ROLLBACK")
        else:
            connection.executemany("DELETE FROM superseded_receipts WHERE receipt_id=?", [(key,) for key in drop])
            renditions.remove_documents(connection, dropped)
            for entry in delta.kept:
                renditions.store_document(connection, entry, api)
            connection.executemany(renditions.SUPERSEDED_INSERT, add)
            connection.execute("DELETE FROM published_selection")
            connection.execute("INSERT INTO published_selection VALUES (?)", (selection,))
            connection.executemany("INSERT OR REPLACE INTO metadata VALUES (?,?)", expected.items())
            connection.execute("INSERT OR REPLACE INTO metadata VALUES ('published_at',?)",
                               (datetime.now(timezone.utc).isoformat(timespec="seconds"),))
            validate_contexts(connection, config, root, {*delta.changed})
            total = len(config["documents"]) + len(config.get("renditions", []))
            if connection.execute("SELECT count(*) FROM documents").fetchone()[0] != total:
                fail("Index document count differs from the selection")
            if load_manifest(manifest, root)[1] != manifest_hash:
                fail("Manifest changed during build; prior index preserved, retry build")
            if (snapshot_hashes(root, config) != hashes
                    or metadata_expected(root, manifest_hash, config) != expected):
                fail("Source, engine, or coverage inputs changed during build; prior index preserved, retry build")
            if publication_guard is not None:
                publication_guard()
            connection.execute("COMMIT")
    except sqlite3.OperationalError as error:
        _rollback(connection)
        raise renditions.NotIncremental("in-place update unavailable: " + str(error)[:80]) from error
    except BaseException:
        _rollback(connection)
        raise
    finally:
        connection.close()
    if not unchanged:
        proof_cache.Computation(root, config).store(db, delta.identity)
    with closing(readonly(db)) as reader:
        reported = count_index(reader)
    return envelope(command="build", fresh=True, database=str(db), root=root, **reported,
                    publication={"mode": "unchanged" if unchanged else "incremental", "fallback": None, **counts})


def _rollback(connection):
    try:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def _clean_build(root, manifest, db, config, manifest_hash, review_snapshot, computation, publication_guard, fallback):
    # This is the one full verification of the selected files; what it read is stamped so the checks
    # around the build can prove nothing changed without reading every file again (Kata 09np).
    verification = proof_cache.Computation(root, config, "verified")
    stamps = proof_cache.Stamps()
    try:
        selected, rendition_identity = renditions.inputs(
            root, config, rendition_api(root), review_snapshot=review_snapshot, stamps=stamps)
        proof_cache.remember(verification, rendition_identity, stamps)
    except (IndexError_, ValueError, OSError):
        # A missing or non-private extraction is a ValueError from the catalog's private-file check.
        refuse_changed_files(root, config)
        raise
    expected = metadata_expected(root, manifest_hash, config, rendition_identity, review_snapshot)
    if db.exists():
        existing = readonly(db)
        existing.close()
    db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    no_symlinks(db.parent)
    # Only dedicated generated directories receive a permission change.
    local = root / "tools/context_index/.local"
    if local.exists():
        no_symlinks(local)
        local.chmod(0o700)
    if db.parent.name == ".local":
        db.parent.chmod(0o700)
    temporary = db.with_name(f".{db.name}.build-{uuid.uuid4().hex}.sqlite3")
    connection = None
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(descriptor)
        connection = sqlite3.connect(temporary)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA journal_mode=OFF")
        connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
        connection.execute(f"PRAGMA user_version={SCHEMA}")
        connection.executescript(DDL)
        connection.executemany("INSERT INTO metadata VALUES (?,?)", expected.items())
        connection.execute("INSERT INTO published_selection VALUES (?)", (json.dumps(config, sort_keys=True),))
        connection.execute("INSERT INTO metadata VALUES ('published_at',?)",
                           (datetime.now(timezone.utc).isoformat(timespec="seconds"),))
        hashes = {}
        for document in config["documents"]:
            path = document["path"]
            raw = source_path(root, path).read_bytes()
            hashes[path] = digest(raw)
            text = raw.decode("utf-8")
            nodes, aliases, introduction, lines = parse_document(path, text)
            definitions = reference_definitions(text)
            intro = [(start, end, "".join(lines[start:end])) for start, end in introduction]
            connection.execute("INSERT INTO documents VALUES (?,?,?,?,?)", (
                path, hashes[path], document["role"], json.dumps(intro), json.dumps(definitions),
            ))
            connection.execute("INSERT INTO document_confidence VALUES (?,?,?)",
                               (path, "normal", json.dumps(confidence.label())))
            ids = {}
            for index, node in enumerate(nodes):
                locator = path + ("#" + node["anchor"] if node["anchor"] else "")
                cursor = connection.execute(
                    "INSERT INTO sections (path,locator,title,kind,line_start,line_end,"
                    "parent_id,lead_end,text,lead_text,table_header) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (path, locator, node["title"], node["kind"], node["start"] + 1,
                     node["end"], ids.get(node["parent"]), node["lead_end"],
                     node["text"], node["lead_text"], json.dumps(node["table_header"])),
                )
                ids[index] = cursor.lastrowid
                # Index lead-ins, not overlapping whole descendant trees.
                connection.execute("INSERT INTO search_fts(rowid,title,text) VALUES (?,?,?)",
                                   (cursor.lastrowid, "" if node["kind"] == "preamble" else node["title"],
                                    node["lead_text"]))  # a preamble's title is its anchor, not its content
            connection.executemany("INSERT INTO aliases VALUES (?,?)", (
                (path + ("#" + anchor if anchor else ""), ids[index])
                for anchor, index in aliases.items()
            ))
        api = rendition_api(root)
        renditions.store(connection, selected, api, renditions.superseded(root, config, api))
        validate_contexts(connection, config, root)
        connection.commit()
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            fail("Index integrity check failed")
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            fail("Index relationship validation failed")
        counts = count_index(connection)
        connection.close()
        connection = None
        if load_manifest(manifest, root)[1] != manifest_hash:
            fail("Manifest changed during build; prior index preserved, retry build")
        if (snapshot_hashes(root, config) != hashes
                or metadata_expected(root, manifest_hash, config) != expected):
            fail("Source, engine, or coverage inputs changed during build; prior index preserved, retry build")
        no_symlinks(db)
        if db.exists():
            existing = readonly(db)
            existing.close()
        with temporary.open("rb") as handle:
            os.fsync(handle.fileno())
        if publication_guard is not None:
            publication_guard()
        os.replace(temporary, db)
        # Readers reuse this identity while the stores it was read from keep their file identity.
        computation.store(db, rendition_identity)
        return envelope(command="build", fresh=True, database=str(db), root=root, **counts,
                        publication={"mode": "clean", "fallback": fallback, "documents_written": len(selected),
                                     "documents_removed": None, "documents_unchanged": 0})
    finally:
        if connection is not None:
            connection.close()
        if temporary.exists():
            temporary.unlink()


def refuse_changed_files(root, config):
    """Publication refuses changed retained files explicitly: when the full verification failed, name
    every selected file that no longer matches its pin (kind, path, problem, expected, found), not just
    the first one opened. The prior index stays published and readable, with its documents flagged by
    the recorded audit. Returns when no file differs, so the original refusal stands."""
    from tools.context_index import integrity
    try:
        found, total = integrity.selection_mismatches(root, config, limit=20)
    except (IndexError_, OSError, ValueError, sqlite3.Error):
        return
    if not total:
        return
    lines = [f"{item['kind']} {item['path']}: {item['problem']} (expected {item['expected']}, "
             f"found {item['found']})" for item in found]
    fail(f"Publication refused: {total} selected file(s) differ from the hashes recorded at ingest; "
         "the prior index is preserved. " + "; ".join(lines) + (f"; and {total - len(found)} more" if total > len(found) else "")
         + ". Restore them from backup or re-ingest the documents through intake, then build again.")


def count_index(connection):
    counts = {name: connection.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
              for name in ("documents", "sections")}
    if has_table(connection, "document_confidence"):
        levels = dict(connection.execute("SELECT level,count(*) FROM document_confidence GROUP BY level"))
        reasons = dict(connection.execute(
            "SELECT json_extract(r.value,'$.code') AS code,count(*) FROM document_confidence c, "
            "json_each(c.label,'$.reasons') r GROUP BY code ORDER BY code"))
        counts["confidence"] = {"contract": confidence.CONTRACT,
                                **{level: levels.get(level, 0) for level in confidence.LEVELS},
                                "low_reasons": reasons}
    return counts


def has_table(connection, name):
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


@contextmanager
def open_index(root, manifest, db, config, manifest_hash, expected=None, *, reuse=False):
    """Open the index read-only and yield ``(connection, stale)``; ``stale()`` is ``freshness`` for the
    arguments given here, so a reader checks before and after its work with the same call. The connection
    closes on exit. See ``freshness`` for ``expected`` and ``reuse``."""
    with closing(readonly(db)) as connection:
        yield connection, lambda: freshness(connection, root, manifest, db, config, manifest_hash,
                                            expected, reuse=reuse)


SCHEMA_TABLES = (("published_selection", "selection"), ("rendition_documents", "rendition"), ("document_confidence", "confidence"),
                 ("superseded_receipts", "supersession"), ("document_pins", "pin"))


def schema_reasons(connection):
    """The first missing table of a published index as a one-item reason list (empty when all exist)."""
    for table, name in SCHEMA_TABLES:
        if not has_table(connection, table):
            return [f"{name} schema missing; run build"]
    return []


def stale_documents(connection):
    """``{path: reason}`` of the documents a snapshot reader found changed since publication (empty
    unless ``snapshot.install`` recorded them on this connection)."""
    if connection.execute("SELECT 1 FROM sqlite_temp_master WHERE name='stale_documents'").fetchone() is None:
        return {}
    return dict(connection.execute("SELECT path,reason FROM temp.stale_documents"))


def freshness(connection, root, manifest, db, config, manifest_hash, expected=None, *, reuse=False):
    """Reasons the index is stale; ``expected`` is a ``metadata_expected`` the caller just computed.

    ``reuse`` (readers only, never publication) takes the rendition identity from what the catalog and
    review events pin, without opening any selected file; ``integrity.audit`` reports a file that no
    longer matches its pin. Publication verifies every file in full.
    """
    no_symlinks(db)
    actual = dict(connection.execute("SELECT key,value FROM metadata"))
    if expected is None:
        expected = metadata_expected(root, manifest_hash, config, pinned=reuse, cache_db=db if reuse else None)
    reasons = [f"metadata changed: {key}" for key in expected if actual.get(key) != expected[key]]
    missing = schema_reasons(connection)
    if missing:
        return [*reasons, *missing]
    stored = dict(connection.execute(
        "SELECT path,hash FROM documents WHERE path NOT IN (SELECT path FROM rendition_documents)"))
    current = {}
    for document in config["documents"]:
        path = document["path"]
        try:
            current[path] = digest(source_path(root, path).read_bytes())
        except (IndexError_, OSError) as error:
            reasons.append(f"source unavailable: {path}: {error}")
    if set(stored) != {document["path"] for document in config["documents"]}:
        reasons.append("manifest document set changed")
    reasons.extend(f"source changed: {path}" for path in current if current[path] != stored.get(path))
    if load_manifest(manifest, root)[1] != manifest_hash:
        reasons.append("manifest changed during read")
    return reasons


def envelope(*, root=None, **values):
    settings = policy.for_root(root)[0]
    return {"audience": settings["audience"], "notice": NOTICE, "handling": settings["handling"], **values}


def query_terms(query):
    terms = re.findall(r"[^\W_]+", query, re.UNICODE)
    if not terms:
        fail("Search requires at least one word or number, not just punctuation")
    if len(query) > 4096 or len(terms) > 100:
        fail("Search is limited to 4096 characters and 100 literal terms")
    return terms


def fts_term(term):
    return '"' + term.replace('"', '""') + '"'


def literal_query(query):
    return " AND ".join(fts_term(term) for term in query_terms(query))


SOURCE_HASH = re.compile(r"[0-9a-f]{64}")
MAX_VERSIONS = 1000


def check_versions(versions):
    """``versions`` as a sorted list of source hashes, or None; refuses anything else."""
    if versions is None:
        return None
    if (not isinstance(versions, (list, tuple, set, frozenset)) or len(versions) > MAX_VERSIONS
            or not all(isinstance(item, str) and SOURCE_HASH.fullmatch(item) for item in versions)):
        fail(f"versions must be at most {MAX_VERSIONS} SHA-256 source hashes (64 lowercase hexadecimal)")
    return sorted(set(versions))


def validate_scope(connection, path, versions, low_confidence="include"):
    """Refuse what search refuses, so absence never reports an invalid scope as indexed absence. Returns
    the checked ``versions`` list (or None)."""
    if low_confidence not in LOW_CONFIDENCE:
        fail("--low-confidence must be one of " + ", ".join(LOW_CONFIDENCE))
    if path is not None:
        relative_name(path)
        if connection.execute("SELECT 1 FROM documents WHERE path=?", (path,)).fetchone() is None:
            fail(f"Search path is not in the selection: {path}")
        if path in stale_documents(connection):
            fail(f"Search path changed since publication (stale): {path}; run build")
    return check_versions(versions)


def scope_clause(path, versions, connection=None):
    """SQL (over ``sections s``, ``documents d``) and parameters narrowing a search to one document and/or
    to documents whose source hash is listed. The same narrowing serves search and absence."""
    clause, parameters = "", []
    if connection is not None and stale_documents(connection):
        clause += " AND s.path NOT IN (SELECT path FROM temp.stale_documents)"
    if path is not None:
        clause += " AND s.path=?"
        parameters.append(path)
    if versions is not None:
        clause += " AND d.hash IN (SELECT value FROM json_each(?))"
        parameters.append(json.dumps(versions))
    return clause, parameters


def term_presence(connection, terms, path, versions=None):
    """Count sections matching each term alone, over the existing index; adds no schema."""
    restriction, extra = scope_clause(path, versions, connection)
    counts = {}
    for term in dict.fromkeys(terms):
        counts[term] = connection.execute(
            "SELECT count(*) FROM search_fts JOIN sections s ON s.id=search_fts.rowid "
            "JOIN documents d ON d.path=s.path WHERE search_fts MATCH ?" + restriction,
            [fts_term(term), *extra]).fetchone()[0]
    return counts


def classify_absence(connection, query, path, versions=None, low_confidence="include"):
    """Explain a zero-result search without quoting the corpus or claiming a fact is absent."""
    versions = validate_scope(connection, path, versions, low_confidence)
    counts = term_presence(connection, query_terms(query), path, versions)
    absent = [term for term, count in counts.items() if not count]
    classification = ("absent-corpus" if len(absent) == len(counts)
                      else "absent-partial" if absent else "present-uncombined")
    if len(absent) == len(counts):
        matching_any = 0
    else:
        restriction, extra = scope_clause(path, versions, connection)
        matching_any = connection.execute(
            "SELECT count(DISTINCT s.id) FROM search_fts JOIN sections s ON s.id=search_fts.rowid "
            "JOIN documents d ON d.path=s.path WHERE search_fts MATCH ?" + restriction,
            [" OR ".join(fts_term(term) for term in counts), *extra]).fetchone()[0]
    return {
        "classification": classification, "terms": len(counts), "absent_terms": len(absent),
        "sections_matching_any": matching_any,
        "scope": "path" if path is not None else "versions" if versions is not None else "selection",
        "caveat": ABSENCE[classification],
    }


LOW_CONFIDENCE = ("include", "last", "exclude")
# A document node and its preamble sections hold the same lead-in. A query that matches a preamble section is
# answered by that section's precise locator, and the document node answers only a query no single preamble
# section holds (terms spread over several lines), so one passage is never returned twice (Kata a2kx).
PREAMBLE_PRECEDENCE = (" AND NOT (s.kind='document' AND EXISTS (SELECT 1 FROM search_fts JOIN sections q "
                       "ON q.id=search_fts.rowid WHERE search_fts MATCH ? AND q.path=s.path AND q.kind='preamble'))")


def _without_overlaps(fetch, limit):
    """The first ``limit`` ranked rows, skipping a row whose lines overlap a better-ranked row of the
    same document when either is a rendition heading section: it contains its line records, so a
    passage is returned once, by whichever ranks higher (Markdown document sections keep their
    nested hits). Fetches more rows until ``limit`` are kept or none remain."""
    count = limit * 4
    while True:
        rows = fetch(count)
        kept = []
        for row in rows:
            if not any(other["path"] == row["path"] and "rendition-heading" in (other["kind"], row["kind"])
                       and other["line_start"] <= row["line_end"] and row["line_start"] <= other["line_end"]
                       for other in kept):
                kept.append(row)
                if len(kept) == limit:
                    return kept
        if len(rows) < count:
            return kept
        count *= 4


def _passages(rows):
    """Matching passages among ``rows``: a rendition heading section that contains a matching line
    record is the same passage as that record, so it is counted once (as search returns it once)."""
    records = {}
    for row in rows:
        if row["kind"] != "rendition-heading":
            records.setdefault(row["path"], []).append((row["line_start"], row["line_end"]))
    return sum(1 for row in rows if row["kind"] != "rendition-heading" or not any(
        row["line_start"] <= start and end <= row["line_end"] for start, end in records.get(row["path"], ())))


_EXTRACTION_RECEIPT = re.compile(r"/D(\d+)/[a-f0-9]{64}/extraction\.json$")


def receipt_number(path):
    """The catalog receipt number of an extraction path, or -1 for any other document.

    Receipt IDs rise as the catalog grows, so among equally ranked hits the higher number is the
    newer edition; ordering by path would put the older receipt first (Kata 979w)."""
    found = _EXTRACTION_RECEIPT.search(path)
    return int(found.group(1)) if found else -1


def lexical_search(connection, query, limit, path, *, root=None, low_confidence="include", versions=None,
                   as_of=None):
    """The lexical (FTS5 BM25) lane: ranked section hits with their raw scores, before any envelope.

    Every filter is applied in SQL before ``LIMIT``: ``path`` (one selected document), ``versions``
    (only documents whose source hash is listed) and ``low_confidence`` (``include`` keeps low-confidence
    hits in rank order, ``last`` ranks them after every normal hit, ``exclude`` leaves them out and counts
    them). Returns ``hits`` (the discovery records), parallel ``scores`` (raw ``bm25``, lower is better) and
    ``versions`` (each hit's document source hash), plus the confidence block, the mode used, the excluded
    count (``exclude`` only) and ``filtered`` (set when exclusion emptied the result). ``as_of``
    (YYYY-MM-DD, default today UTC) evaluates declared document validity windows: an expired or
    not-yet-effective document is a low-confidence hit carrying its ``validity``; the result's ``as_of``
    is echoed when reads carry validity."""
    if not 1 <= limit <= 50:
        fail("--limit must be between 1 and 50")
    if low_confidence not in LOW_CONFIDENCE:
        fail("--low-confidence must be one of " + ", ".join(LOW_CONFIDENCE))
    connection.create_function("receipt_number", 1, receipt_number, deterministic=True)
    versions = validate_scope(connection, path, versions, low_confidence)
    parameters = [literal_query(query)] * 2  # the match, and the preamble precedence's own match
    restriction, extra = scope_clause(path, versions, connection)
    parameters.extend(extra)
    matching = ("FROM search_fts JOIN sections s ON s.id=search_fts.rowid "
                "JOIN documents d ON d.path=s.path JOIN document_confidence c ON c.path=s.path "
                "WHERE search_fts MATCH ?" + PREAMBLE_PRECEDENCE + restriction)
    # Sections carrying an open claim correction are low confidence at read time, like low documents.
    from tools.context_index import corrections
    placed = corrections.sections(connection, corrections.place(connection, corrections.load(root)))
    from tools.context_index import contradictions
    disputed = corrections.sections(connection, contradictions.place(connection, contradictions.load(root)))
    from tools.context_index import questions
    asked = corrections.sections(connection, questions.place(connection, questions.load(root)))
    corrected = json.dumps(sorted(key for key, found in placed.items() if any(p["open"] for p in found)))
    # Documents the recorded integrity audit flagged are low confidence too (``integrity-changed``).
    flagged = integrity_flags.load(connection)
    from tools.context_index import recency, validity as document_validity
    validity = document_validity.read(connection, root, as_of)
    changed = json.dumps(sorted({*flagged.documents, *validity.not_current_paths()}))
    low = ("(c.level='low' OR s.id IN (SELECT value FROM json_each(?)) "
           "OR s.path IN (SELECT value FROM json_each(?)))")
    # An expired or not-yet-effective document follows every current one, whatever its relevance (Kata cmdj).
    demoted = json.dumps(validity.not_current_paths())
    order = " ORDER BY " + {"last": low, "include": "s.path IN (SELECT value FROM json_each(?))",
                            "exclude": "1=0"}[low_confidence] + ","
    statement = ("SELECT s.*,d.role,d.hash AS source_hash,c.label AS confidence,bm25(search_fts) AS raw_score,"
                 "snippet(search_fts,1,'','',' … ',36) AS excerpt "
                 + matching + (" AND NOT " + low if low_confidence == "exclude" else "")
                 + order + "bm25(search_fts),receipt_number(s.path) DESC,s.path,s.line_start LIMIT ?")
    arguments = [*parameters, *([corrected, changed] if low_confidence != "include" else [demoted])]
    corrected_ids, changed_paths = set(json.loads(corrected)), set(json.loads(changed))

    def tier(row):  # the rank tier: ``low_confidence=last`` keeps every low-confidence hit behind the rest
        if low_confidence == "last" and (json.loads(row["confidence"])["level"] == "low"
                                         or row["id"] in corrected_ids or row["path"] in changed_paths):
            return "low"
        return validity.view(row["path"])["state"]

    def ranked(count):
        rows = connection.execute(statement, [*arguments, count]).fetchall()
        return recency.rank([recency.Candidate(
            row, -row["raw_score"], tier(row), receipt_number(row["path"]),
            validity.family(row["path"]), lambda path=row["path"]: validity.effective_at(connection, path)[0])
            for row in rows], validity.as_of.isoformat())
    rows = _without_overlaps(ranked, limit)
    hits, labels = [], []
    for row in rows:
        hit = {
            "locator": row["locator"], "path": row["path"], "title": row["title"],
            "role": row["role"], "line_start": row["line_start"], "line_end": row["line_end"],
            "excerpt": row["excerpt"][:600], "caveat": DISCOVERY,
        }
        label = validity.apply(row["path"], flagged.apply(row["path"], json.loads(row["confidence"])))
        labels.append(corrections.flag_hit(hit, label, placed.get(row["id"])))
        if validity.shown():
            hit["validity"] = validity.view(row["path"])
        contradictions.flag_hit(hit, disputed.get(row["id"]))
        questions.flag_hit(hit, asked.get(row["id"]))
        origin = confidence.origin_label(label)
        if origin is not None:
            hit["origin"] = origin
        hits.append(hit)
    for hit in hits:
        location = connection.execute("SELECT payload FROM rendition_locations WHERE locator=?",
                                      (hit["locator"],)).fetchone()
        if location:
            hit["source_location"] = json.loads(location[0])
            payload = connection.execute("SELECT payload FROM rendition_documents WHERE path=?",
                                         (hit["path"],)).fetchone()[0]
            if json.loads(payload)["format"] == "docling":
                hit["line_start"] = None
                hit["line_end"] = None
                hit["line_basis"] = "retained-extraction-byte-range-and-json-pointer"
            else:
                hit["line_basis"] = "extraction-json; source_location identifies original line or XML element"
    result = {"hits": hits, "scores": [row["raw_score"] for row in rows],
              "versions": [row["source_hash"] for row in rows], "low_confidence": low_confidence,
              "confidence": confidence.summary(labels), "excluded": None, "filtered": None,
              "as_of": validity.as_of.isoformat() if validity.shown() else None}
    if low_confidence == "exclude":
        result["excluded"] = _passages(connection.execute(
            "SELECT s.path,s.kind,s.line_start,s.line_end " + matching + " AND " + low,
            [*parameters, corrected, changed]).fetchall())
    if not hits and result["excluded"]:
        result["filtered"] = {
            "classification": "low-confidence-excluded",
            "caveat": "Matching sections exist but are all low confidence and were excluded; "
                      "search with low_confidence include or last to read them with their reasons.",
        }
    return result


def search(connection, query, limit, path, *, root=None, low_confidence="include", as_of=None, retriever=None):
    """The ``search`` command's JSON result, served by the ``Retriever`` port's local backend (Kata qmpw).

    ``low_confidence`` keeps low-confidence hits in rank order (``include``), ranks them after every
    normal hit (``last``) or leaves them out and counts them (``exclude``). An invalid request raises
    ``IndexError_``. An empty result that exclusion did not cause carries the lexical absence report.
    ``retriever`` is the backend to use (the command adapter passes the one it built); by default the registry's
    ``local`` backend over ``connection``."""
    from tools.substrate import registry
    from tools.substrate.errors import RetrieverFailure
    if retriever is None:
        retriever = registry.retriever("local", connection=connection, root=root, as_of=as_of)
    filters = {"path": path, "confidence": low_confidence}
    try:
        found = retriever.search(query, limit=limit, filters=filters)
        absence = None
        if not found.hits and found.filtered is None:
            absence = {key: value for key, value in retriever.absence(query, filters=filters).items()
                       if key != "lane"}  # the legacy result never named the lane; the port does
    except RetrieverFailure as failure:
        if isinstance(failure.__cause__, IndexError_):
            raise failure.__cause__ from None
        raise
    result = envelope(root=root, command="search", query=query, discovery_only=True, caveat=DISCOVERY,
                      hits=[hit.record for hit in found.hits], low_confidence=found.mode,
                      confidence=found.confidence)
    if found.as_of is not None:
        result["as_of"] = found.as_of
    if found.mode == "exclude":
        result["low_confidence_excluded"] = found.excluded
    if found.filtered is not None:
        result["filtered"] = found.filtered
    elif absence is not None:
        result["absence"] = absence
    return result


def reference_definitions(text):
    definitions = {}
    lines = text.splitlines(keepends=True)
    for number, line in enumerate(visible_lines(lines), 1):
        match = REFERENCE.match(line)
        if match:
            key = " ".join(match[1].lower().split())
            definitions.setdefault(key, {
                "target": match[2] or match[3], "text": lines[number - 1], "line": number,
            })
    return definitions


def main(argv=None):
    """Lazy delegation to the command adapter, which the MCP server runs as this module."""
    from tools.context_index.cli import main as run
    return run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
