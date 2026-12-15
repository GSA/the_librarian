"""Agent contradictions at read time: where each active one sits in the current index, and how it is shown
next to the text it contradicts.

Unlike a claim correction, a contradiction is unverified agent testimony about a source the reader has not
opened, so it never lowers a confidence label (an agent could otherwise push a document out of a
``low_confidence=exclude`` search). It is surfaced beside the text, marked ``origin: agent-contradiction``
with its authority relation, contradicting source and an operator disposition, and the model-written text
arrives wrapped as untrusted. Placement follows the claim exactly as corrections do (``drift``).
"""

from tools.context_index import corrections as placing
from tools.context_index.context_index import fail

SHOWN = 10  # per piece or search hit; the rest are counted, never silently dropped


def _store():
    try:
        from tools.review_events import contradictions
    except ImportError as error:
        fail(f"Agent-contradiction store unavailable; install ./tools/context-mcp: {error}")
    return contradictions


def load(root):
    """The validated contradiction snapshot, or None without a store; an invalid store refuses the read."""
    store = _store()
    try:
        return store.read(root if root is not None else store.contract.ROOT)
    except store.contract.ReviewError as error:
        fail(f"Agent-contradiction store failed validation; no result returned: {error}")


def _entry(store, snapshot, record, drift):
    source = {**record["source"], "observed_behavior": {"untrusted_text": record["source"]["observed_behavior"]}}
    value = {"contradiction_id": record["contradiction_id"], "origin": "agent-contradiction",
             "authority_relation": record["authority_relation"],
             "guidance": store.RELATIONS[record["authority_relation"]],
             "claim": record["target"]["claim"], "source": source, "actor": record["actor"],
             "recorded_at": record["recorded_at"], "disposition": snapshot.disposition(record["contradiction_id"]),
             "source_verified": record["source"]["kind"] == "corpus_document", "handling": store.HANDLING}
    if drift is not None:
        value["drift"] = drift
    return value


def place(connection, snapshot):
    """One placement per active contradiction: its current section, drift and display entry."""
    if snapshot is None:
        return []
    store = _store()
    placements = []
    for record in snapshot.active():
        target = record["target"]
        section, drift = placing.drift(connection, target)
        placements.append({"path": target["path"], "section": section, "claim": store.corrections.normalize(target["claim"]),
                           "drift": drift, "open": False,
                           "entry": _entry(store, snapshot, record, drift)})
    return placements


def _shown(found):
    entries = [placement["entry"] for placement in found]
    return entries[:SHOWN], len(entries) - SHOWN


def annotate_pieces(connection, pieces, placements):
    """List the active contradictions next to the pieces that carry their claims."""
    if not placements:
        return
    for piece, found in placing.matching(connection, pieces, placements):
        piece["contradictions"], omitted = _shown(found)
        if omitted > 0:
            piece["contradictions_omitted"] = omitted


def annotate_excerpts(excerpts, placements):
    """The same listing for the excerpts of a section read in pages."""
    if not placements:
        return
    for piece, found in placing.matching_excerpts(excerpts, placements):
        piece["contradictions"], omitted = _shown(found)
        if omitted > 0:
            piece["contradictions_omitted"] = omitted


def sections(connection, placements):
    """``{section id: [placement]}`` for the search entries a placement applies to."""
    return placing.sections(connection, placements)


def flag_hit(hit, found):
    """A search hit's contradiction flag: identifiers only; read the locator with get for the detail."""
    if found:
        hit["contradictions"] = {
            "active": [placement["entry"]["contradiction_id"] for placement in found][:SHOWN],
            "relations": sorted({placement["entry"]["authority_relation"] for placement in found}),
            "origin": "agent-contradiction",
            "notice": "Unverified agent-reported contradictions of this text. Read the locator with get to see "
                      "each one's relation, contradicting source and guidance."}


def summary(connection, snapshot):
    """Status counts: active contradictions by relation, and those whose claim drifted."""
    if snapshot is None:
        return {"store": "absent"}
    placements = place(connection, snapshot)
    relations, drifted = {}, {}
    for placement in placements:
        relations[placement["entry"]["authority_relation"]] = relations.get(
            placement["entry"]["authority_relation"], 0) + 1
        if placement["drift"] is not None:
            drifted[placement["drift"]] = drifted.get(placement["drift"], 0) + 1
    return {"store": "present", "state_token": snapshot.state["state_token"],
            "contradictions": snapshot.state["contradictions"], "active": len(placements),
            "by_relation": relations, "active_drifted": drifted}
