"""Open human questions at read time: which unresolved questions cite the text being read, shown beside it.

A question is agent testimony that a claim awaits a human decision (``tools/review_events/questions.py``). It
never lowers a confidence label and never hides source text: the reader sees the text and that a decision is
pending, so it does not pick a side. Placement follows each cited claim exactly as corrections and
contradictions do (``drift``); a question citing several claims marks every piece that carries one of them, once.
The model-written question and option text arrives wrapped as untrusted.
"""

from tools.context_index import corrections as placing
from tools.context_index.context_index import overlay_store, read_overlay

SHOWN = 10  # per piece or search hit; the rest are counted, never silently dropped
LABEL = "Open-question"


def _store():
    return overlay_store("questions", LABEL)


def load(root):
    """The validated question snapshot, or None without a store; an invalid store refuses the read."""
    return read_overlay("questions", LABEL, root)


def _wrap(value):
    return None if value is None else {"untrusted_text": value}


def _entry(store, snapshot, record, target, drift):
    value = {"question_id": record["question_id"], "origin": "open-question",
             "status": snapshot.status(record["question_id"]), "question": _wrap(record["question"]),
             "options": [_wrap(option) for option in record["options"]], "claim": target["claim"],
             "task_ref": record["task_ref"], "actor": record["actor"], "recorded_at": record["recorded_at"],
             "handling": store.HANDLING}
    if drift is not None:
        value["drift"] = drift
    return value


def place(connection, snapshot):
    """One placement per claim an active question cites: its current section, drift and display entry."""
    if snapshot is None:
        return []
    store = _store()
    placements = []
    for record in snapshot.active():
        for citation in record["citations"]:
            if citation["kind"] != "corpus":
                continue
            target = citation["target"]
            section, drift = placing.drift(connection, target)
            placements.append({"path": target["path"], "section": section,
                               "claim": store.corrections.normalize(target["claim"]), "drift": drift,
                               "open": False, "entry": _entry(store, snapshot, record, target, drift)})
    return placements


def _shown(found):
    entries = {}
    for placement in found:
        entries.setdefault(placement["entry"]["question_id"], placement["entry"])
    listed = list(entries.values())
    return listed[:SHOWN], len(listed) - SHOWN


def _mark(piece, found):
    piece["open_questions"], omitted = _shown(found)
    if omitted > 0:
        piece["open_questions_omitted"] = omitted


def annotate_pieces(connection, pieces, placements):
    """List the active questions next to the pieces that carry their cited claims."""
    if not placements:
        return
    for piece, found in placing.matching(connection, pieces, placements):
        _mark(piece, found)


def annotate_excerpts(excerpts, placements):
    """The same listing for the excerpts of a section read in pages."""
    if not placements:
        return
    for piece, found in placing.matching_excerpts(excerpts, placements):
        _mark(piece, found)


def flag_hit(hit, found):
    """A search hit's flag: identifiers only; read the locator with get for the detail."""
    if found:
        ids = sorted({placement["entry"]["question_id"] for placement in found})
        hit["open_questions"] = {
            "active": ids[:SHOWN], "origin": "open-question",
            "notice": "A human decision about this text is pending. Read the locator with get to see each "
                      "question; do not pick a side on the cited claims yourself."}


def summary(connection, snapshot):
    """Status counts: active questions, and the placements whose cited claim drifted."""
    if snapshot is None:
        return {"store": "absent"}
    drifted = {}
    for placement in place(connection, snapshot):
        if placement["drift"] is not None:
            drifted[placement["drift"]] = drifted.get(placement["drift"], 0) + 1
    return {"store": "present", "state_token": snapshot.state["state_token"], "questions": snapshot.state["questions"],
            "by_status": snapshot.state["by_status"], "active": len(snapshot.active()),
            "active_drifted": drifted}
