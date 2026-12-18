"""Resolve a cited section anchor in the current index, fail closed (Kata dhtr).

A citation is ``<path>#<anchor>``; ``resolve`` answers which section it names now, by what means, and whether
the text under it still hashes as it did when cited. It is the one place the local backend turns a cited
anchor into a section, so ``get``, ``get_many``, ``10ee`` source-hash pins and claim corrections share it.

``status`` is one of:

- ``resolved``: one section. ``tier`` says how: ``anchor`` (the section's own anchor), ``alias`` (an
  unambiguous alias of it: a leaf slug or an explicit ``<a id>`` anchor), or
  ``claim-quote`` (the anchor is gone but the caller's quoted claim is in the own text of exactly one heading
  or entry section of the same document, or of exactly one preamble line or page; a quote across several
  preamble lines belongs to no one section and stays ``missing``).
- ``stale``: the section is found (``tier`` says how) but its text no longer hashes as ``expected_content_sha256``;
  the result names ``current_content_sha256`` and never carries text.
- ``missing``: no section matches, or the quote is in several sections or none. Nothing is guessed: a specific
  anchor never resolves to a neighbouring section or to the whole document. The flat numbered slugs earlier
  indexes gave repeated headings (``notes-1``) are retired and are simply not indexed; a numbered name that is
  a current anchor (``notes-2``, the second ``Notes``) is exact, and a pinned ``expected_content_sha256``
  turns a citation that meant another heading into ``stale``.
- ``superseded``: the receipt was replaced via ``correction_of``; the result names the replacement.

The local backend does exact anchor or alias, and the quote fallback; a backend's own chunk identifiers never
appear in ``resolved_locator``. No section text is returned.
"""
import re

from tools.context_index import anchors
from tools.context_index.context_index import canonical_locator, fail

SHA256 = re.compile(r"[0-9a-f]{64}")
SPANS = ("rendition-heading",)  # heading spans of a rendition overlap the line records they group


def _normalize(text):
    return " ".join(text.split())


def section_hash(text):
    """The content hash of one section's Markdown (``anchors.section_sha256``); a document's docbank
    envelope is metadata and is left out, as the grammar's document hash leaves it out."""
    data = text.encode("utf-8")
    return anchors.section_sha256(data[anchors.envelope_length(data):])


def content_hash(connection, row):
    """The section's content hash as docbank states it. A heading section runs from its heading line to the
    next heading of its level or above, so anchor lines the index files with a neighbour (``<a id>`` before a
    heading) do not move it; the hash is read from the document under the shared grammar. Other sections
    (anchored entries and table rows, rendition records) hash their own text."""
    locator = row["locator"]
    path, _, fragment = locator.partition("#")
    if row["kind"] == "heading":
        document = connection.execute("SELECT text FROM sections WHERE path=? AND kind='document'",
                                      (path,)).fetchone()
        if document is not None:
            for section in anchors.describe(document["text"])["sections"]:
                if section["anchor_id"] == fragment:
                    return section["content_sha256"]
    return section_hash(row["text"])


def _result(requested, status, **values):
    return {"status": status, "requested_locator": requested, "tier": None, "resolved_locator": None,
            "resolved_anchor": None, **values}


def _found(connection, requested, tier, row, expected):
    digest = content_hash(connection, row)
    locator = row["locator"]
    found = _result(requested, "resolved", tier=tier, resolved_locator=locator,
                    resolved_anchor=locator.partition("#")[2], content_sha256=digest)
    if expected is not None and expected != digest:
        found = {key: value for key, value in found.items() if key != "content_sha256"}
        found.update(status="stale", expected_content_sha256=expected, current_content_sha256=digest)
    return found


def _own_text(row, children):
    """The text of ``row`` that no descendant section (a subheading, an anchored entry or table row) holds:
    the section's own words, wherever its children sit inside it."""
    lines = row["text"].splitlines(keepends=True)
    spans = [(child["line_start"], child["line_end"]) for child in children]
    return "".join(line for number, line in enumerate(lines, row["line_start"])
                   if not any(first <= number <= last for first, last in spans))


def by_quote(connection, path, claim):
    """The one section of ``path`` that holds the whitespace-collapsed ``claim`` in its own text, else None.

    A section's own text leaves out its subsections, so a quote in a child is the child's and never also its
    parent's. A claim in several sections, in none, or across several preamble lines is never guessed (the
    document node is not a candidate). A rendition keeps one record per physical line and heading spans
    that group them: a claim inside one record is that record's; a claim across lines is the one span's."""
    rows = connection.execute("SELECT id,parent_id,locator,kind,line_start,line_end,text FROM sections "
                              "WHERE path=? ORDER BY id", (path,)).fetchall()
    children = {}
    for row in rows:
        children.setdefault(row["parent_id"], []).append(row)
    records = [row for row in rows if row["kind"] not in SPANS and row["kind"] != "document"
               and claim in _normalize(_own_text(row, children.get(row["id"], ())))]
    if records:
        return records[0] if len(records) == 1 else None
    spans = [row for row in rows if row["kind"] in SPANS and claim in _normalize(row["text"])]
    return spans[0] if len(spans) == 1 else None


def section_for(connection, locator):
    """The section row whose own anchor or alias is ``locator`` (already canonical), else None: exact only."""
    return connection.execute("SELECT s.* FROM aliases a JOIN sections s ON s.id=a.section_id WHERE a.locator=?",
                              (locator,)).fetchone()


def resolve(connection, locator, *, expected_content_sha256=None, claim=None, root=None):
    """The section ``locator`` names in the current index; see the module docstring for the result."""
    if expected_content_sha256 is not None and (
            not isinstance(expected_content_sha256, str) or SHA256.fullmatch(expected_content_sha256) is None):
        fail("Expected content hash must be 64 lowercase hexadecimal characters (SHA-256)")
    if claim is not None and (not isinstance(claim, str) or not _normalize(claim)):
        fail("A claim to follow must be a nonempty string")
    requested = canonical_locator(locator, root)
    row = section_for(connection, requested)
    if row is not None:
        return _found(connection, requested, "anchor" if row["locator"] == requested else "alias", row,
                      expected_content_sha256)
    path, _, fragment = requested.partition("#")
    if not fragment and connection.execute("SELECT 1 FROM rendition_documents WHERE path=?", (path,)).fetchone():
        text = "".join(item[0] for item in connection.execute(
            "SELECT text FROM sections WHERE path=? AND kind!='rendition-heading' ORDER BY id", (path,)))
        return _found(connection, requested, "anchor", {"locator": path, "kind": "document", "text": text},
                      expected_content_sha256)
    if connection.execute("SELECT 1 FROM documents WHERE path=?", (path,)).fetchone() is None:
        from tools.context_index import packets
        superseded = packets.superseded_packet(connection, requested, root=root, command="resolve")
        if superseded is None:
            fail(f"Locator not indexed: {requested}; use search or select a manifest-listed section")
        return _result(requested, "superseded", **{key: superseded[key] for key in (
            "superseded_by_receipt", "replacement_locator", "replacement_document_locator")})
    if claim is not None:
        section = by_quote(connection, path, _normalize(claim))
        if section is not None:
            return _found(connection, requested, "claim-quote", section, expected_content_sha256)
    return _result(requested, "missing")
