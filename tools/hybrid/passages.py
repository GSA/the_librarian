"""The unit hybrid search embeds: a passage (Kata bdq2; choice and sizes in docs/design/hybrid-search.md).

A published index holds one section per extraction record (lines or elements, typically a few hundred characters)
plus a heading section per Markdown heading. Embedding every section would cost one vector per record. A passage
instead groups consecutive extraction records of one document, starting a new passage at each heading and whenever
``max_chars`` would be exceeded; its text is the covering heading title and the records' search text. A document
with no extraction records (a maintained Markdown document) contributes one passage per section.

A passage is named by its first record's locator (so a hit can be read with ``get``) and keyed for reuse by the
SHA-256 of the exact text that is embedded: unchanged text is never embedded twice, in one document or across
documents.
"""
import hashlib

RECORD, HEADING = "extraction-record", "rendition-heading"
SCOPES = ("all", "normal")


def content_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def documents(connection, scope="all"):
    """``[(path, source hash, confidence level)]`` of the documents a scope embeds, in path order."""
    where = " WHERE c.level='normal'" if scope == "normal" else ""
    return [tuple(row) for row in connection.execute(
        "SELECT d.path,d.hash,c.level FROM documents d JOIN document_confidence c ON c.path=d.path"
        + where + " ORDER BY d.path")]


def _covering(headings, start):
    found = ""
    for first, last, title in headings:
        if first <= start <= last:
            found = title
    return found


def _passage(title, rows, kind):
    text = "\n".join(row["text"].strip() for row in rows)
    return {"locator": rows[0]["locator"], "last_locator": rows[-1]["locator"], "kind": kind,
            "line_start": rows[0]["line_start"], "line_end": rows[-1]["line_end"], "title": title, "body": text}


def document_passages(connection, path, max_chars):
    """The passages of one document: dicts with ``locator``, ``last_locator``, ``kind`` (``records`` or
    ``section``), ``line_start``, ``line_end``, ``text`` (what is embedded, cut to ``max_chars``) and
    ``content_sha256``."""
    rows = connection.execute(
        "SELECT s.id,s.locator,s.title,s.kind,s.line_start,s.line_end,f.text FROM sections s "
        "JOIN search_fts f ON f.rowid=s.id WHERE s.path=? ORDER BY s.line_start,s.id", (path,)).fetchall()
    headings = [(row["line_start"], row["line_end"], row["title"]) for row in rows if row["kind"] == HEADING]
    starts = {first for first, _, _ in headings}
    found, group, size = [], [], 0

    def flush():
        nonlocal group, size
        if group:
            found.append(_passage(_covering(headings, group[0]["line_start"]), group, "records"))
        group, size = [], 0
    for row in rows:
        if row["kind"] == HEADING or not (row["text"] or "").strip():
            continue
        if row["kind"] != RECORD:
            flush()
            found.append(_passage(row["title"], [row], "section"))
            continue
        length = len(row["text"].strip()) + 1
        if group and (row["line_start"] in starts or size + length > max_chars):
            flush()
        group.append(row)
        size += length
    flush()
    for item in found:
        body = item.pop("body")
        text = ((item.pop("title") or "") + "\n" + body).strip()[:max_chars]
        item["text"], item["content_sha256"] = text, content_hash(text)
    return found
