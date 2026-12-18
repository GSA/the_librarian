"""Answer cards at read time: match a question to operator-approved cards and re-verify each one's quoted
sources against the live index before returning it.

A card (``tools/review_events/cards.py``) is a vetted summary, never evidence. It is returned as
``matched`` only while every quoted claim still resolves: the document is selected and its source hash
is the one recorded, the locator is indexed and still contains the quote (whitespace-collapsed), no
open claim correction applies to the quoted text, and no recorded integrity audit flags the document.
Otherwise the card is returned as ``stale`` with its reasons and without its answer, and the caller
falls back to ``search`` and ``get``. Only approved cards are considered; proposed and retired ones are
never shown to a reader. Card text is read from its own store and is never indexed, searched or placed
in a ``get`` packet, so it cannot corroborate itself.

Questions match on literal terms: lowercase words without common function words. A card matches when its
question's terms equal the asked terms, or when they share at least two terms and the shared terms are at
least half of all the terms either has (Jaccard 0.5). Ranking is by that score, then the newer card.
"""

from contextlib import closing
import re

from tools import policy
from tools.context_index import corrections, flags as integrity_flags
from tools.context_index.context_index import (
    envelope, fail, get_section, load_manifest, readonly, stale_documents, validate_db_path,
)

MAX_LIMIT = 10
MIN_SHARED = 2
THRESHOLD = 0.5
STOP = frozenset("a an the is are was were be been of to for in on at by with and or how what when who whom "
                 "which where why do does did can could should would will it its this that these those "
                 "i we you they our your their there".split())
WORD = re.compile(r"[^\W_]+", re.UNICODE)
NOTICE = ("Operator-approved answer cards are vetted summaries, not source text and not independent evidence. "
          "A matched card's quoted sources were just re-verified against the live index; read each quoted "
          "locator with get before citing it, and cite the source, never the card. A stale card is not an "
          "answer: its reasons say what changed; fall back to search and get. no_match never shows that "
          "nothing is known.")


def _store():
    try:
        from tools.review_events import cards
    except ImportError as error:
        fail(f"Answer-card store unavailable; install ./tools/context-mcp: {error}")
    return cards


def terms(text):
    return frozenset(word for word in WORD.findall(text.casefold()) if word not in STOP)


def score(asked, card_question):
    """Similarity of two questions' term sets in 0..1; 0 when they do not match."""
    if not asked or not card_question:
        return 0.0
    if asked == card_question:
        return 1.0
    shared = len(asked & card_question)
    union = len(asked | card_question)
    return shared / union if shared >= MIN_SHARED and shared / union >= THRESHOLD else 0.0


class _Read:
    """A read-only connection to the published index and the snapshot ``state`` it was assessed as.

    ``recheck`` refuses the result when the snapshot (published time, pending, stale) or a whole-index
    input changed while it was assembled; ``stamp`` adds the pending and published-at fields."""

    def __init__(self, root, manifest=None, db=None):
        from tools.context_index import snapshot
        self.snapshots = snapshot
        self.root = root
        self.manifest = policy.selection_path(root, manifest)
        self.config, self.manifest_hash = load_manifest(self.manifest, root)
        self.db = validate_db_path(root, db or root / policy.validate_instance_roots(root)["context_index_db"])
        self.connection = readonly(self.db)
        try:
            self.state = self._assess("Index is stale; run build before using answer cards. ")
        except Exception:
            self.connection.close()
            raise

    def _assess(self, prefix):
        state = self.snapshots.assess(self.connection, self.root, self.manifest, self.db, self.config,
                                      self.manifest_hash)
        if state.reasons:
            fail(prefix + "; ".join(state.reasons))
        return state

    def recheck(self):
        after = self._assess("Index became stale during read; run build. ")
        if (after.stale, after.pending, after.published_at) != (
                self.state.stale, self.state.pending, self.state.published_at):
            fail("Index became stale during read; run build. The published snapshot changed")

    def stamp(self, result):
        return self.snapshots.stamp_stale(self.state.stamp(result), self.state)

    def close(self):
        self.connection.close()


def _fresh(root, manifest=None, db=None):
    """A read-only connection to the published index, refusing a whole-index-stale one."""
    return _Read(root, manifest, db).connection


def locate(root, claims):
    """The stored claims for ``claims`` (``locator`` and ``quote``): each quote must be in the fresh index now."""
    store = _store()
    stored = []
    with closing(_fresh(root)) as connection:
        for claim in claims:
            section = get_section(connection, claim["locator"], root)
            if section["path"] in stale_documents(connection):
                fail(f"Index is stale for {section['path']}: it changed since publication; run build")
            if store.normalize(claim["quote"]) not in store.normalize(section["text"]):
                fail(f"Quote is not in the indexed text at {section['locator']}; quote it exactly as get returns it")
            source_hash = connection.execute("SELECT hash FROM documents WHERE path=?",
                                             (section["path"],)).fetchone()[0]
            rendition = connection.execute("SELECT json_extract(payload,'$.source.receipt_id') "
                                           "FROM rendition_documents WHERE path=?", (section["path"],)).fetchone()
            stored.append({"locator": section["locator"], "path": section["path"], "source_hash": source_hash,
                           "receipt_id": rendition[0] if rendition else None, "quote": claim["quote"],
                           "quote_sha256": store.quote_hash(claim["quote"])})
    return stored


def _reasons(connection, card, placements, flagged):
    """The reasons ``card`` is stale in this index (empty when every quoted claim verifies)."""
    store = _store()
    reasons = []
    for claim in card["claims"]:
        found = {"locator": claim["locator"]}
        document = connection.execute("SELECT hash FROM documents WHERE path=?", (claim["path"],)).fetchone()
        if document is None:
            reasons.append({**found, "code": "document-missing"})
            continue
        if document["hash"] != claim["source_hash"]:
            reasons.append({**found, "code": "source-changed", "recorded_source_hash": claim["source_hash"],
                            "current_source_hash": document["hash"]})
        if claim["path"] in flagged.documents:
            reasons.append({**found, "code": "integrity-changed"})
        if claim["path"] in stale_documents(connection):
            reasons.append({**found, "code": "source-changed-since-publication"})
        section = connection.execute(
            "SELECT s.line_start,s.line_end,s.text FROM aliases a JOIN sections s ON s.id=a.section_id "
            "WHERE a.locator=?", (claim["locator"],)).fetchone()
        if section is None:
            reasons.append({**found, "code": "locator-missing"})
        elif store.normalize(claim["quote"]) not in store.normalize(section["text"]):
            reasons.append({**found, "code": "quote-not-found"})
        else:
            opened = corrections.open_ids(placements, claim["path"], section["line_start"], section["line_end"],
                                          claim["quote"])
            if opened:
                reasons.append({**found, "code": "open-correction", "correction_ids": opened})
    return reasons


def verify_for_approval(root, card):
    """Problems that stop ``card`` from being approved now (empty when it verifies against the fresh index)."""
    with closing(_fresh(root)) as connection:
        placements = corrections.place(connection, corrections.load(root))
        found = _reasons(connection, card, placements, integrity_flags.load(connection))
    return [f"{item['code']} at {item['locator']}" for item in found]


def _matched(snapshot, card):
    view = snapshot.view(card)
    return {"card_id": card["card_id"], "question": card["question"], "answer": card["answer"],
            "approved_by": view["approved_by"], "approved_at": view["approved_at"],
            "learning_id": card["learning_id"],
            "claims": [{key: claim[key] for key in ("locator", "source_hash", "receipt_id", "quote")}
                       for claim in card["claims"]]}


def match(root, question, limit=MAX_LIMIT, manifest=None, db=None):
    """The cards matching ``question``: ``matches`` re-verified now, ``stale`` ones with reasons, or no_match."""
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_LIMIT:
        fail(f"--limit must be an integer from 1 to {MAX_LIMIT}")
    asked = terms(question)
    if not asked:
        fail("Question needs at least one word or number that is not a common function word")
    if len(question) > 4096:
        fail("Question is limited to 4096 characters")
    store = _store()
    try:
        snapshot = store.read(root)
    except store.contract.ReviewError as error:
        fail(f"Answer-card store failed validation; no result returned: {error}")
    result = {"command": "match-cards", "notice": NOTICE, "matches": [], "stale": []}
    read = _Read(root, manifest, db)  # refused for every question, like search and get
    with closing(read.connection) as connection:
        if snapshot is None:
            read.recheck()
            return read.stamp(envelope(root=root, status="no_match", store="absent", **result))
        ranked = sorted(((score(asked, terms(card["question"])), snapshot.sequence[card["card_id"]], card)
                         for card in snapshot.cards if snapshot.status(card["card_id"]) == "approved"),
                        key=lambda item: (-item[0], -item[1]))
        candidates = [(value, card) for value, _, card in ranked if value > 0][:limit]
        if candidates:
            placements = corrections.place(connection, corrections.load(root))
            flagged = integrity_flags.load(connection)
            for value, card in candidates:
                reasons = _reasons(connection, card, placements, flagged)
                if reasons:
                    result["stale"].append({"card_id": card["card_id"], "question": card["question"],
                                            "score": round(value, 3), "status": "stale", "reasons": reasons})
                else:
                    result["matches"].append({**_matched(snapshot, card), "score": round(value, 3),
                                              "status": "matched"})
        read.recheck()
    return read.stamp(envelope(root=root, status="matched" if result["matches"] else "no_match",
                               store="present", state_token=snapshot.state["state_token"], **result))
