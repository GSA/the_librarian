"""Claim corrections at read time: where each recorded correction sits in the current index, whether its
claim drifted, and how it marks the pieces and search hits that carry the claim.

Corrections are applied when text is read, never built into the index, so recording one needs no
rebuild. A correction applies to indexed text on the same path whose coordinates overlap the corrected
section and that contains the quoted claim (whitespace-collapsed); when the claim is no longer in that
section (``claim-not-found``) it applies to all overlapping text. When the locator is gone but the
document is still indexed it follows the quoted claim to the one section that holds it and stays active
(``relocated_to`` names that section, and the retriever port's claim-quote resolution makes the same
choice), else it follows the claim within that document (``locator-missing``), or marks
the whole document when the claim is gone too (``locator-and-claim-missing``). A drifted open
correction therefore stays visible until it is confirmed or retracted; only a document that left the
index (``document-missing``) shows it in status alone.
"""

from contextlib import closing
import json

from tools.context_index import confidence, resolution
from tools.context_index.context_index import fail, get_section, overlay_store, read_overlay, readonly

LABEL = "Claim-correction"


def _store():
    return overlay_store("corrections", LABEL)


def target(root, locator, claim):
    """The stored target of a new correction; the claim must be in the fresh index's text now."""
    store = _store()
    from tools.context_index import snapshot
    manifest, config, manifest_hash, db = snapshot.resolve(root)
    with closing(readonly(db)) as connection:
        reader = snapshot.Reader(root, manifest, db, config, manifest_hash, connection=connection)
        state = reader.begin("Index is stale; run build before recording a correction. ")
        section = get_section(connection, locator, root)
        if section["path"] in state.stale:
            fail(f"Document changed since publication (stale): {section['path']}; run build before recording a correction")
        if store.normalize(claim) not in store.normalize(section["text"]):
            fail(f"Claim is not in the indexed text at {section['locator']}; quote it exactly as get returns it")
        source_hash = connection.execute("SELECT hash FROM documents WHERE path=?", (section["path"],)).fetchone()[0]
        rendition = connection.execute("SELECT payload FROM rendition_documents WHERE path=?",
                                       (section["path"],)).fetchone()
    return {"locator": section["locator"], "path": section["path"], "line_start": section["line_start"],
            "line_end": section["line_end"], "source_hash": source_hash,
            "receipt_id": json.loads(rendition[0])["source"]["receipt_id"] if rendition else None,
            "claim": claim, "claim_sha256": store.claim_hash(claim)}


def load(root):
    """The validated correction snapshot, or None without a store; an invalid store refuses the read."""
    return read_overlay("corrections", LABEL, root)


def _cite(source):
    return None if source is None else {key: value for key, value in source.items() if value is not None}


def _entry(snapshot, record, drift, moved_to=None):
    value = {"correction_id": record["correction_id"], "kind": record["kind"], "status": snapshot.status(record),
             "claim": record["target"]["claim"]}
    if record["statement"] is not None:
        value["statement"] = record["statement"]
    value.update(summary=record["summary"], source=_cite(record["source"]), actor=record["actor"],
                 recorded_at=record["recorded_at"])
    if drift is not None:
        value["drift"] = drift
    if moved_to is not None:
        value["relocated_to"] = moved_to
    resolver = snapshot.resolved_by.get(record["correction_id"])
    if resolver is not None:
        resolution = snapshot.by_id[resolver]
        value["resolved_by"] = {key: resolution[key] for key in ("correction_id", "kind", "summary", "actor",
                                                                  "recorded_at")}
        value["resolved_by"]["source"] = _cite(resolution["source"])
    return value


# A stored locator names a section by its anchor or by a current alias (a leaf slug or an explicit ``<a id>``).
SECTION = ("SELECT s.id,s.path,s.line_start,s.line_end,s.text,d.hash FROM aliases a "
           "JOIN sections s ON s.id=a.section_id JOIN documents d ON d.path=s.path WHERE a.locator=?")


def relocated(connection, target_):
    """The section the correction's quoted claim moved to when its locator no longer resolves: the one
    section of the same document whose own text holds the quote (the retriever port's claim-quote
    resolution), else None. A claim in several sections, or in none, is never guessed."""
    found = resolution.by_quote(connection, target_["path"], _store().normalize(target_["claim"]))
    return None if found is None else connection.execute(SECTION, (found["locator"],)).fetchone()


def drift(connection, target_):
    """``(section, drift)``: where the quoted claim of a stored target sits in the current index, and how
    it moved (None when claim, locator and source are all unchanged). When the locator is gone but exactly
    one section of the document still holds the quote, the correction follows it there and stays active
    (``section`` is that section; ``relocated`` names it)."""
    store = _store()
    section = connection.execute(SECTION, (target_["locator"],)).fetchone()
    claim = store.normalize(target_["claim"])
    if section is None:
        section = relocated(connection, target_)
        if section is not None:
            return section, ("source-changed" if section["hash"] != target_["source_hash"] else None)
        texts = [row[0] for row in connection.execute("SELECT text FROM sections WHERE path=?",
                                                      (target_["path"],))]
        if not texts:
            return None, "document-missing"
        if any(claim in store.normalize(text) for text in texts):
            return None, "locator-missing"
        return None, "locator-and-claim-missing"
    if claim not in store.normalize(section["text"]):
        return section, "claim-not-found"
    if section["hash"] != target_["source_hash"]:
        return section, "source-changed"
    return section, None


def place(connection, snapshot):
    """One placement per correct/dispute record: its current section, drift and display entry."""
    if snapshot is None:
        return []
    store = _store()
    placements = []
    for record in snapshot.records:
        if record["kind"] not in store.OPENING:
            continue
        target_ = record["target"]
        section, drift_ = drift(connection, target_)
        moved_to = None
        if section is not None and connection.execute(
                "SELECT 1 FROM aliases WHERE locator=? AND section_id=?", (target_["locator"], section["id"])
        ).fetchone() is None:
            moved_to = connection.execute("SELECT locator FROM sections WHERE id=?", (section["id"],)).fetchone()[0]
        placements.append({"path": target_["path"], "section": section, "claim": store.normalize(target_["claim"]),
                           "drift": drift_, "open": snapshot.status(record) == "open",
                           "entry": _entry(snapshot, record, drift_, moved_to)})
    return placements


def attribution(record, status):
    """Who recorded a correction and how far to trust it, stated on every lookup row."""
    return {"origin": "claim-correction", "who": record["actor"], "when": record["recorded_at"],
            "status": status, "source_verified": False, "handling": _store().NOTICE}


def lookup(connection, snapshot, *, locator=None, path=None, status="all", limit=25, after=0):
    """One page of recorded corrections for the ``corrections`` command, each opening record with where its
    claim sits in the current index (``drift``, ``relocated_to``) and every row with its attribution.
    Read-only; the caller has already refused a stale index."""
    if snapshot is None:
        return {"store": "absent", "notice": _store().NOTICE, "records": [], "count": 0, "total_matching": 0, "next_after": None}
    result = snapshot.query(locator=locator, path=path, status=status, limit=limit, after=after)
    rows = []
    for row in result.pop("records"):
        record = row["record"]
        if record["kind"] in _store().OPENING:
            section, moved = drift(connection, record["target"])
            if moved is not None:
                row["drift"] = moved
            if section is not None and connection.execute(
                    "SELECT 1 FROM aliases WHERE locator=? AND section_id=?",
                    (record["target"]["locator"], section["id"])).fetchone() is None:
                row["relocated_to"] = connection.execute(
                    "SELECT locator FROM sections WHERE id=?", (section["id"],)).fetchone()[0]
        row["attribution"] = attribution(record, row["status"])
        rows.append(row)
    return {"store": "present", "notice": _store().NOTICE, **result, "records": rows, "count": len(rows)}


def applies_to(placement, path, start, end, text):
    section, drift = placement["section"], placement["drift"]
    if placement["path"] != path or drift == "document-missing":
        return False
    if drift == "locator-and-claim-missing":
        return True
    if section is not None and (start > section["line_end"] or end < section["line_start"]):
        return False
    return drift == "claim-not-found" or placement["claim"] in _store().normalize(text)


def open_ids(placements, path, start, end, quote):
    """IDs of the open corrections that dispute ``quote`` (a claim inside it, or one containing it) in the
    section at lines ``start``-``end`` of ``path``."""
    normalized = _store().normalize(quote)
    return [placement["entry"]["correction_id"] for placement in placements
            if placement["open"] and applies_to(
                placement, path, start, end, placement["claim"] if normalized in placement["claim"] else quote)]


def _detail(placement):
    entry = placement["entry"]
    detail = f"{entry['correction_id']} {entry['kind']}: {entry['summary']}"
    if "statement" in entry:
        detail += f" Corrected: {entry['statement']}"
    source = entry["source"]
    detail += " Source: " + ("question answered by " + source["answered_by"] if source["type"] == "question"
                             else source.get("receipt_id") or source.get("locator"))
    if "drift" in entry:
        detail += f" ({entry['drift']})"
    return detail if len(detail) <= confidence.DETAIL_LIMIT else detail[:confidence.DETAIL_LIMIT - 1] + "…"


def _mark(item, found):
    """Attach ``found`` placements to a piece and add the open ones to its label."""
    item["corrections"] = [placement["entry"] for placement in found]
    opened = [placement for placement in found if placement["open"]]
    if opened:
        item["confidence"] = confidence.with_reason(item["confidence"], "open-correction",
                                                    [_detail(placement) for placement in opened])


def annotate_pieces(connection, pieces, placements):
    """Show corrections next to the pieces that carry their claims (exact pieces, any format)."""
    if not placements:
        return
    for piece, found in matching(connection, pieces, placements):
        _mark(piece, found)


def matching(connection, pieces, placements):
    """``(piece, [placement])`` for each piece that carries at least one placement's claim."""
    found = []
    for piece in pieces:
        start, end = piece["line_start"], piece["line_end"]
        if start is None:
            row = connection.execute("SELECT line_start,line_end FROM sections WHERE locator=?",
                                     (piece["locator"],)).fetchone()  # a piece's locator is canonical
            if row is None:
                continue
            start, end = row
        here = [placement for placement in placements
                if applies_to(placement, piece["path"], start, end, piece["text"])]
        if here:
            found.append((piece, here))
    return found


def claim_lines(claim, lines, first):
    """Spans ``[(first, last)]`` of the physical lines each whitespace-collapsed ``claim`` occurrence
    touches in ``lines`` (the first being line number ``first``). ``claim`` is already collapsed."""
    tokens, offset, words = [], 0, []
    for number, line in enumerate(lines, first):
        for word in line.split():
            tokens.append((offset, offset + len(word), number))
            words.append(word)
            offset += len(word) + 1
    collapsed, spans, at = " ".join(words), [], 0
    while claim and (at := collapsed.find(claim, at)) != -1:
        touched = [number for start, stop, number in tokens if start < at + len(claim) and stop > at]
        spans.append((touched[0], touched[-1]))
        at += 1
    return spans


def matching_excerpts(excerpts, placements):
    """``(piece, [placement])`` for the excerpts of a section read in parts (pages).

    Each excerpt is ``(piece, whole)``: the lines of the section actually returned and the complete
    section it was cut from (``path``, ``line_start``, ``line_end``, ``text``, and ``lines`` when its
    line numbers are physical). A claim is matched against the whole section, then shown on every
    excerpt whose lines the claim touches, so a claim cut by a page boundary marks both pages. A
    claim that drifted away from its section (its place is unknown), or one whose lines cannot be
    placed (a record without physical lines), marks every excerpt of the section."""
    found = []
    for piece, whole in excerpts:
        here = []
        for placement in placements:
            if not applies_to(placement, whole["path"], whole["line_start"], whole["line_end"], whole["text"]):
                continue
            spans = None
            if (placement["drift"] in (None, "source-changed") and whole.get("lines") is not None
                    and piece["line_start"] is not None):
                spans = claim_lines(placement["claim"], whole["lines"], whole["line_start"])
            if not spans or any(first <= piece["line_end"] and piece["line_start"] <= last
                                for first, last in spans):
                here.append(placement)
        if here:
            found.append((piece, here))
    return found


def annotate_excerpts(excerpts, placements):
    """Show corrections on page excerpts (see ``matching_excerpts``)."""
    if not placements:
        return
    for piece, found in matching_excerpts(excerpts, placements):
        _mark(piece, found)


def sections(connection, placements):
    """``{section id: [placement]}`` for the search entries a placement applies to. Search indexes a
    section's lead text, so a claim matches there; a section whose claim drifted flags itself only."""
    found = {}
    for placement in placements:
        section, drift = placement["section"], placement["drift"]
        if drift == "document-missing":
            continue
        for row in connection.execute("SELECT id,line_start,line_end,lead_text FROM sections WHERE path=?",
                                      (placement["path"],)):
            if drift == "claim-not-found":
                applies = row["id"] == section["id"]
            else:
                applies = applies_to(placement, placement["path"], row["line_start"], row["line_end"],
                                   row["lead_text"])
            if applies:
                found.setdefault(row["id"], []).append(placement)
    return found


def flag_hit(hit, label, found):
    """A search hit's compact confidence and correction flag."""
    if found:
        item = {"confidence": label}
        _mark(item, found)
        label = item["confidence"]
        hit["corrections"] = {
            "open": [p["entry"]["correction_id"] for p in found if p["open"]],
            "resolved": [p["entry"]["correction_id"] for p in found if not p["open"]],
            "notice": "Read the locator with get to see each correction's claim, statement and source."}
    hit["confidence"] = confidence.codes(label)
    return label


def summary(connection, snapshot):
    """Status counts: open and resolved corrections, and open ones whose claim drifted."""
    if snapshot is None:
        return {"store": "absent"}
    placements = place(connection, snapshot)
    drifted = {}
    for placement in placements:
        if placement["open"] and placement["drift"] is not None:
            drifted[placement["drift"]] = drifted.get(placement["drift"], 0) + 1
    return {"store": "present", "state_token": snapshot.state["state_token"], "records": len(snapshot.records),
            "open": sum(p["open"] for p in placements), "resolved": sum(not p["open"] for p in placements),
            "open_drifted": drifted}
