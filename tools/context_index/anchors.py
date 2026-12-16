"""Section anchors under the shared grammar ``docbank-section-anchor/v1`` (Kata dhtr).

docbank owns the grammar (docbank#sdts, ``docs/architecture/section-anchors.md`` there) and the local
backend conforms to it, so a citation ``<path>#<anchor>`` names the same section whichever backend serves it.
The shared synthetic fixture ``tests/docbank_anchor_golden/`` pins both implementations to the same output.

- A heading is reduced to plain text (``plain_title``), slugged (``slug``), and made unique among its siblings
  with ``-2``, ``-3``. A section's anchor is its parent's anchor, ``/`` and its slug, so ``guide/setup/notes``.
- A leaf alias is the last slug alone, offered only when exactly one section ends in it and no section has it
  as its full anchor.
- Text before the first heading is cited ``page-<n>`` (a paged rendition whose envelope names the page) or
  ``line-<n>``; the document itself has the empty anchor.
- ``content_sha256`` hashes the section's Markdown without trailing whitespace or ``---`` unit separators; it is
  verification metadata, not part of the anchor.

Headings are the top-level ATX and Setext headings. Text in fenced or indented code, lists, quotes and tables
is content. ``scan_lines`` follows the CommonMark block rules for those cases line by line; it does not model
HTML blocks, so a heading-shaped line inside one is read as a heading.
"""
import hashlib
import re
import unicodedata

GRAMMAR = "docbank-section-anchor/v1"
MAX_TITLE_CHARS = 160
ENVELOPE_CONTRACT = "docbank-sanitized-markdown/v1"
MAX_ENVELOPE_BYTES = 256 << 10

_ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_CLOSING = re.compile(r"(?:^|[ \t]+)#+[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_UNDERLINE = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_THEMATIC = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
_LIST = re.compile(r"^ {0,3}(?:[-+*]|\d{1,9}[.)])(?:[ \t]+|$)")
_QUOTE = re.compile(r"^ {0,3}>")
_HTML_TAG = re.compile(r"<[^>]*>")
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")


def plain_title(markdown):
    """A heading's Markdown as NFC plain text: a link keeps its label; HTML tags, backslash escapes and
    emphasis or code marks go; whitespace collapses; the result stops at 160 code points."""
    plain = _HTML_TAG.sub("", markdown)
    plain = _LINK.sub(r"\1", plain)
    plain = _ESCAPE.sub(r"\1", plain)
    plain = plain.replace("*", "").replace("`", "").replace("~~", "")
    plain = unicodedata.normalize("NFC", " ".join(plain.split()))
    return plain[:MAX_TITLE_CHARS].strip() if len(plain) > MAX_TITLE_CHARS else plain


def _lower(char):
    """Go's simple (one-to-one) lowercasing; Python's full mapping differs only for U+0130."""
    return "i" if char == "\u0130" else char.lower()


def slug(plain):
    """One slug: lowercase, spaces as ``-``, only letters, numbers, marks, ``-`` and ``_`` kept;
    ``section`` when nothing is left."""
    kept = []
    for char in plain:
        for lowered in _lower(char):
            if lowered == " ":
                kept.append("-")
            elif lowered in "-_" or unicodedata.category(lowered)[0] in "LNM":
                kept.append(lowered)
    return "".join(kept) or "section"


def assign(headings):
    """``[(level, plain title)]`` in document order to ``[{anchor_id, alias, heading_path}]``."""
    frames = [{"level": 0, "id": "", "path": [], "used": set()}]
    found, leaves = [], []
    for level, title in headings:
        while len(frames) > 1 and frames[-1]["level"] >= level:
            frames.pop()
        parent = frames[-1]
        base = slug(title)
        leaf, suffix = base, 2
        while leaf in parent["used"]:
            leaf, suffix = f"{base}-{suffix}", suffix + 1
        parent["used"].add(leaf)
        anchor = f"{parent['id']}/{leaf}" if parent["id"] else leaf
        path = [*parent["path"], *([title] if title else [])]
        frames.append({"level": level, "id": anchor, "path": path, "used": set()})
        found.append({"anchor_id": anchor, "alias": "", "heading_path": path})
        leaves.append(leaf)
    counts = {}
    for leaf in leaves:
        counts[leaf] = counts.get(leaf, 0) + 1
    ids = {item["anchor_id"] for item in found}
    for item, leaf in zip(found, leaves):
        if leaf != item["anchor_id"] and counts[leaf] == 1 and leaf not in ids:
            item["alias"] = leaf
    return found


def scan_lines(lines):
    """The top-level headings of ``lines`` (text lines without their terminators), in order.

    Each is ``{first, last, level, title, source, plain, kind}``: the 0-based first and last line (a Setext heading
    spans its text and its underline), the heading level, the display title (the Markdown source, cut at 160
    characters), the whole source title and the plain title, and ``kind`` (``atx`` or ``setext``)."""
    headings, fence, paragraph = [], None, []
    in_list = container = False
    previous_blank = True
    for number, raw in enumerate(lines):
        line = raw.rstrip("\r\n")
        if fence is not None:
            match = _FENCE.match(line)
            if match and match[1][0] == fence[0] and len(match[1]) >= fence[1] and not match[2].strip():
                fence = None
            previous_blank = False
            continue
        if not line.strip():
            paragraph, container, previous_blank = [], False, True
            continue
        indent = len(line.expandtabs(4)) - len(line.expandtabs(4).lstrip(" "))
        opens = _FENCE.match(line)
        atx = _ATX.match(line)
        interrupts = bool(atx or (opens and not (opens[1][0] == "`" and "`" in opens[2])) or _THEMATIC.match(line)
                          or _LIST.match(line) or _QUOTE.match(line))
        if in_list:
            if indent > 0 or (not previous_blank and not interrupts):
                previous_blank = False
                continue
            in_list = False
        previous_blank = False
        if atx:
            title = _CLOSING.sub("", atx[2] or "").strip()
            headings.append({"first": number, "last": number, "level": len(atx[1]), "title": title[:MAX_TITLE_CHARS],
                             "source": title, "plain": plain_title(title), "kind": "atx"})
            paragraph, container = [], False
            continue
        if opens and not (opens[1][0] == "`" and "`" in opens[2]):
            fence, paragraph = (opens[1][0], len(opens[1])), []
            continue
        underline = _UNDERLINE.match(line)
        if underline and paragraph and not container:
            title = " ".join(lines[index].strip() for index in paragraph)
            headings.append({"first": paragraph[0], "last": number, "level": 1 if underline[1][0] == "=" else 2,
                             "title": title[:MAX_TITLE_CHARS], "source": title, "plain": plain_title(title),
                             "kind": "setext"})
            paragraph = []
            continue
        if _THEMATIC.match(line):
            paragraph = []
        elif _LIST.match(line):
            in_list, paragraph = True, []
        elif _QUOTE.match(line):
            container, paragraph = True, []
        elif indent >= 4:
            if paragraph:
                paragraph.append(number)
        elif not container:
            paragraph.append(number)
    return headings


def trim_section_text(text):
    """``text`` (bytes) without trailing whitespace and trailing ``---`` unit separators. A separator stands
    alone after a blank line; a ``---`` straight under a line of text is a Setext underline and stays."""
    while True:
        text = text.rstrip(b" \t\r\n")
        if not text.endswith(b"---"):
            return text
        rest = text[:-3]
        if not rest:
            return b""
        if not _ends_with_blank_line(rest):
            return text
        text = rest


def _ends_with_blank_line(text):
    if not text or not text.endswith(b"\n"):
        return False
    line = text[:-1].rstrip(b" \t\r")
    return not line or line.endswith(b"\n")


def section_sha256(text):
    """SHA-256 (hex) of a section's Markdown bytes, CRLF read as LF, without trailing layout."""
    text = trim_section_text(text)
    if b"\r" in text:
        text = text.replace(b"\r\n", b"\n")
    return hashlib.sha256(text).hexdigest()


def envelope_length(data):
    """Byte length of the leading docbank frontmatter envelope of a retained rendition, or 0 when there is none."""
    opening = f'---\ndocbank:\n  contract: "{ENVELOPE_CONTRACT}"\n'.encode()
    if not data.startswith(opening):
        return 0
    closing = b"\n---\n"
    end = data.find(closing, len(opening) - 1)
    if end < 0:
        return 0
    length = end + len(closing)
    return length if length <= MAX_ENVELOPE_BYTES else 0


def _pages(envelope):
    """``(unit kind, navigation complete, [(byte, page)])`` read from a docbank envelope's text."""
    unit = re.search(r'^\s+unit_kind:\s*"?([A-Za-z_]+)"?', envelope, re.M)
    complete = re.search(r"^\s+navigation:\s*\n(?:\s+.*\n)*?\s+complete:\s*(true|false)", envelope, re.M)
    entries = []
    if "entries:" in envelope:
        for chunk in re.split(r"\n\s*- key:", envelope.split("entries:", 1)[1])[1:]:
            byte, page = re.search(r"\n\s+byte:\s*(\d+)", chunk), re.search(r"\n\s+page:\s*(\d+)", chunk)
            entries.append((int(byte[1]) if byte else 0, int(page[1]) if page else 0))
    return (unit[1] if unit else ""), bool(complete and complete[1] == "true"), entries


def _page_at(pages, offset):
    unit, complete, entries = pages
    if unit != "page" or offset < 0:
        return 0
    found = -1
    for position, (byte, _) in enumerate(entries):
        if byte > offset:
            break
        found = position
    if found < 0 or (found == len(entries) - 1 and not complete):
        return 0
    return entries[found][1]


def describe(text):
    """Every section of a Markdown rendition under the grammar, as the shared fixture states it:
    ``{"sections": [...], "fallback_anchors": [...]}``. Section 0 is the document; the others are its headings
    in order, each with ``level``, ``title``, ``anchor_id``, ``heading_slug`` (the leaf alias, when there is
    one), ``heading_path``, ``content_sha256`` and 1-based inclusive ``line_start`` / ``line_end`` after the
    envelope. ``fallback_anchors`` cites each non-blank line before the first heading."""
    data = text.encode("utf-8")
    front = envelope_length(data)
    body = data[front:]
    pieces = body.split(b"\n")
    offsets, position = [], 0
    for piece in pieces:
        offsets.append(position)
        position += len(piece) + 1
    headings = scan_lines([piece.decode("utf-8", "replace") for piece in pieces])
    assigned = assign([(item["level"], item["plain"]) for item in headings])

    def span(start, end):
        chunk = body[start:end]
        first = 1 + body.count(b"\n", 0, start)
        return section_sha256(chunk), first, first + trim_section_text(chunk).count(b"\n")

    digest, first, last = span(0, len(body))
    sections = [{"level": 0, "title": "", "anchor_id": "", "heading_path": [], "content_sha256": digest,
                 "line_start": first, "line_end": last}]
    for index, item in enumerate(headings):
        start = offsets[item["first"]]
        end = next((offsets[later["first"]] for later in headings[index + 1:] if later["level"] <= item["level"]),
                   len(body))
        digest, first, last = span(start, end)
        section = {"level": item["level"], "title": item["title"], "anchor_id": assigned[index]["anchor_id"],
                   "heading_path": assigned[index]["heading_path"], "content_sha256": digest,
                   "line_start": first, "line_end": last}
        if assigned[index]["alias"]:
            section["heading_slug"] = assigned[index]["alias"]
        sections.append(section)
    root_end = offsets[headings[0]["first"]] if headings else len(body)
    pages = _pages(data[:front].decode("utf-8", "replace")) if front else ("", False, [])
    fallbacks = []
    for number, piece in enumerate(pieces, 1):
        if offsets[number - 1] >= root_end:
            break
        if piece.strip():
            page = _page_at(pages, offsets[number - 1])
            fallbacks.append({"line": number, "anchor_id": f"page-{page}" if page > 0 else f"line-{number}"})
    return {"sections": sections, "fallback_anchors": fallbacks}
