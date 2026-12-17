#!/usr/bin/env python3
"""Append-only operator-approved answer cards: vetted question and answer pairs whose quoted sources are
re-verified against the live index on every read.

A card names a recurring question, the answer an operator vetted, and the quoted claims (locator, source
hash, exact quote) the answer rests on. A card is proposed, then approved or retired by an operator in a
later append; it is never edited. Only approved cards are ever matched, and only while every quote still
resolves in an unchanged source (``tools/context_index/cards.py`` checks that at read time). A card is a
vetted summary, never independent evidence: its text is not indexed, searched or merged into ``get``.

The store sits beside the claim corrections and agent learnings (``<review_events_home>/cards``) for the
same reasons they have their own: a new review-event kind would change the review-event contract hash
every store pins, and a review-event append changes the review state Docling selections bind. Recording a
card changes no source, catalog receipt, review event or index, so no rebuild follows.
"""

from contextlib import closing
import hashlib
import re
import sqlite3
import sys

from tools.review_events import event_store as store, review_events as contract, sqlite_store
from tools.review_events.event_history import fingerprint, require, validate_actor


SCHEMA = 1
APPLICATION_ID = 0x4C524143
CONTRACT = "answer-card-v1"
AUTHORITY = "answer-cards-only"
DB_NAME = "cards.sqlite3"
DDL = """
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE batches(
 revision INTEGER PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, actor TEXT NOT NULL,
 committed_at TEXT NOT NULL, input_hash TEXT NOT NULL, record_count INTEGER NOT NULL CHECK(record_count>0),
 previous_hash TEXT NOT NULL, batch_hash TEXT NOT NULL);
CREATE TABLE entries(
 sequence INTEGER PRIMARY KEY, entry_id TEXT NOT NULL UNIQUE,
 revision INTEGER NOT NULL REFERENCES batches(revision), payload TEXT NOT NULL,
 payload_hash TEXT NOT NULL, previous_hash TEXT NOT NULL, entry_hash TEXT NOT NULL);
CREATE INDEX entries_revision ON entries(revision);
CREATE TRIGGER immutable_metadata_update BEFORE UPDATE ON metadata BEGIN SELECT RAISE(ABORT,'append-only store'); END;
CREATE TRIGGER immutable_metadata_delete BEFORE DELETE ON metadata BEGIN SELECT RAISE(ABORT,'append-only store'); END;
CREATE TRIGGER immutable_batches_update BEFORE UPDATE ON batches BEGIN SELECT RAISE(ABORT,'append-only store'); END;
CREATE TRIGGER immutable_batches_delete BEFORE DELETE ON batches BEGIN SELECT RAISE(ABORT,'append-only store'); END;
CREATE TRIGGER immutable_entries_update BEFORE UPDATE ON entries BEGIN SELECT RAISE(ABORT,'append-only store'); END;
CREATE TRIGGER immutable_entries_delete BEFORE DELETE ON entries BEGIN SELECT RAISE(ABORT,'append-only store'); END;
"""
TRIGGERS = {name: sql for sql, name in re.findall(r"^(CREATE TRIGGER (\w+) .*? END);$", DDL, re.M)}
NOTICE = ("Operator-approved answer cards: vetted summaries, not source text and not independent evidence. "
          "A card is matched only while every quoted source is unchanged and still quotes as recorded; "
          "cite the quoted source locators (read them with get), never the card. Authorized local use only.")

DECISIONS = ("approved", "retired")
STATES = ("proposed", *DECISIONS)
CARD_FIELDS = ("entry", "card_id", "question", "answer", "claims", "learning_id", "actor", "recorded_at")
DECISION_FIELDS = ("entry", "decision_id", "card_id", "decision", "reason", "actor", "recorded_at")
CLAIM_FIELDS = ("locator", "path", "source_hash", "receipt_id", "quote", "quote_sha256")
DRAFT_CARD = ("question", "answer", "claims", "learning_id")
DRAFT_CLAIM = ("locator", "quote")
DRAFT_DECISION = ("card_id", "decision", "reason")
LIMITS = {"question": 1000, "answer": 4000, "quote": 1000, "locator": 1000, "reason": 1000}
MAX_CLAIMS = 5
MAX_RECORDS = 20
MAX_ENTRIES = 20000
MIN_RECEIPT_CHARS = 4000  # a write receipt (identifiers and state, no submitted text) always fits
CARD_ID = re.compile(r"crd-[a-f0-9]{20}")
DECISION_ID = re.compile(r"dec-[a-f0-9]{20}")
LEARNING_ID = re.compile(r"lrn-[a-f0-9]{20}")
RECEIPT = re.compile(r"D0*[1-9][0-9]*")
HASH = re.compile(r"[a-f0-9]{64}")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def normalize(text):
    """Whitespace-collapsed text; quotes match and hash in this form so reflowed lines still match."""
    return " ".join(text.split())


def quote_hash(quote):
    return hashlib.sha256(normalize(quote).encode("utf-8")).hexdigest()


def _text(value, name, nullable=False):
    if value is None and nullable:
        return
    limit = LIMITS[name]
    require(isinstance(value, str) and value.strip() and CONTROL.search(value) is None and len(value) <= limit,
            f"{name} must be nonempty text of at most {limit} characters without control characters")


_registered, _exact = sqlite_store.registered, sqlite_store.exact


def check_claim(claim):
    _exact(claim, CLAIM_FIELDS, "claim")
    _text(claim["locator"], "locator")
    contract.relative(claim["path"])
    require(claim["locator"] == claim["path"] or claim["locator"].startswith(claim["path"] + "#"),
            "Claim locator is not in its path")
    require(isinstance(claim["source_hash"], str) and HASH.fullmatch(claim["source_hash"]) is not None,
            "Invalid claim source_hash")
    require(claim["receipt_id"] is None or isinstance(claim["receipt_id"], str)
            and RECEIPT.fullmatch(claim["receipt_id"]) is not None, "Invalid claim receipt_id")
    _text(claim["quote"], "quote")
    require(claim["quote_sha256"] == quote_hash(claim["quote"]), "quote_sha256 does not hash the quote")


def check_card(record):
    _exact(record, CARD_FIELDS, "Card record")
    require(record["entry"] == "card", "Not a card record")
    require(isinstance(record["card_id"], str) and CARD_ID.fullmatch(record["card_id"]) is not None,
            "Invalid card_id")
    _text(record["question"], "question")
    _text(record["answer"], "answer")
    claims = record["claims"]
    require(isinstance(claims, list) and 1 <= len(claims) <= MAX_CLAIMS,
            f"A card rests on 1 to {MAX_CLAIMS} quoted claims")
    for claim in claims:
        check_claim(claim)
    require(len({(c["locator"], c["quote_sha256"]) for c in claims}) == len(claims), "Duplicate quoted claim")
    require(record["learning_id"] is None or isinstance(record["learning_id"], str)
            and LEARNING_ID.fullmatch(record["learning_id"]) is not None, "Invalid learning_id")
    validate_actor(record["actor"])
    contract.timestamp(record["recorded_at"])


def check_decision(record):
    _exact(record, DECISION_FIELDS, "Decision record")
    require(record["entry"] == "decision", "Not a decision record")
    require(isinstance(record["decision_id"], str) and DECISION_ID.fullmatch(record["decision_id"]) is not None,
            "Invalid decision_id")
    require(isinstance(record["card_id"], str) and CARD_ID.fullmatch(record["card_id"]) is not None,
            "Invalid card_id")
    require(record["decision"] in DECISIONS, "decision must be one of " + ", ".join(DECISIONS))
    _text(record["reason"], "reason")
    validate_actor(record["actor"])
    contract.timestamp(record["recorded_at"])


def check_record(record):
    require(isinstance(record, dict) and record.get("entry") in ("card", "decision"),
            "Entry must be a card or a decision")
    (check_card if record["entry"] == "card" else check_decision)(record)


def entry_id(record):
    return record["card_id" if record["entry"] == "card" else "decision_id"]


def replay(records, cards=None, current=None):
    """Validate ``records`` in order after an already validated history.

    Returns ``(cards, current)``: card records by ID and each one's decision history. A proposed card
    may be approved or retired; an approved card may be retired; a retired card is final.
    """
    cards = dict(cards or {})
    current = {key: list(value) for key, value in (current or {}).items()}
    seen = set(cards) | {item["decision_id"] for history in current.values() for item in history}
    for record in records:
        check_record(record)
        require(entry_id(record) not in seen, "Duplicate entry ID")
        seen.add(entry_id(record))
        if record["entry"] == "card":
            cards[record["card_id"]] = record
            current[record["card_id"]] = []
            continue
        target = cards.get(record["card_id"])
        require(target is not None, "decision names an unknown card: " + record["card_id"])
        history = current[record["card_id"]]
        state = history[-1]["decision"] if history else "proposed"
        require(state != "retired", "A retired card cannot be decided again")
        require(record["decision"] != state, "Card is already " + state)
        require(contract.timestamp(record["recorded_at"]) >= contract.timestamp(target["recorded_at"]),
                "A decision cannot predate its card")
        history.append(record)
    return cards, current


class Snapshot:
    """One validated history: cards in store order with their decision histories."""

    def __init__(self, state, records):
        self.state, self.records = state, records
        self.by_id, self.history = replay(records)
        self.sequence = {entry_id(record): number for number, record in enumerate(records, 1)}
        self.cards = [record for record in records if record["entry"] == "card"]

    def status(self, card_id):
        history = self.history[card_id]
        return history[-1]["decision"] if history else "proposed"

    def approval(self, card_id):
        """The decision that approved ``card_id``, or None."""
        return next((item for item in self.history[card_id] if item["decision"] == "approved"), None)

    def view(self, record):
        """One card as an operator sees it: the record, its state and who decided what, when."""
        card_id = record["card_id"]
        approval = self.approval(card_id)
        return {"sequence": self.sequence[card_id], "card": record, "status": self.status(card_id),
                "approved_by": None if approval is None else approval["actor"],
                "approved_at": None if approval is None else approval["recorded_at"],
                "decisions": self.history[card_id]}

    def query(self, *, status="all", text=None, limit=10, after=0):
        require(type(limit) is int and 1 <= limit <= 100, "limit must be an integer from 1 to 100")
        require(type(after) is int and after >= 0, "after must be a nonnegative sequence")
        require(status in (*STATES, "all"), "status must be all or one of " + ", ".join(STATES))
        if text is not None:
            _text(text, "question")
        needle = text.casefold() if text else None
        matches = [record for record in self.cards
                   if (status == "all" or self.status(record["card_id"]) == status)
                   and (needle is None or needle in record["question"].casefold()
                        or needle in record["answer"].casefold())]
        later = [record for record in matches if self.sequence[record["card_id"]] > after]
        selected = later[:limit]
        return {"state": dict(self.state), "notice": NOTICE, "cards": [self.view(r) for r in selected],
                "count": len(selected), "total_matching": len(matches),
                "next_after": self.sequence[selected[-1]["card_id"]] if len(later) > len(selected) else None}


# ---------------------------------------------------------------------------------------------- storage

def contract_hash():
    return fingerprint({"contract": CONTRACT, "ddl": DDL, "decisions": DECISIONS, "card": CARD_FIELDS,
                        "decision": DECISION_FIELDS, "claim": CLAIM_FIELDS, "limits": LIMITS,
                        "bounds": [MAX_CLAIMS, MAX_RECORDS]})


def inspect(connection):
    """``(state, records)`` after checking structure, both hash chains and every record."""
    metadata, revision, records, head_hash, batch_head_hash = STORE.inspect_chain(
        connection, triggers=TRIGGERS, id_of=entry_id, check_record=check_record, max_entries=MAX_ENTRIES)
    _, history = replay(records)
    counts = {name: 0 for name in STATES}
    for versions in history.values():
        counts[versions[-1]["decision"] if versions else "proposed"] += 1
    state = STORE.build_state(metadata, revision, head_hash, batch_head_hash,
                              {"entries": len(records), "cards": len(history), "by_status": counts})
    return state, records


STORE = sqlite_store.SqliteStore(
    directory="cards", db_name=DB_NAME, application_id=APPLICATION_ID, schema=SCHEMA, ddl=DDL,
    authority=AUTHORITY, label="Answer-card", contract_hash=contract_hash, inspect=inspect,
    snapshot_cls=Snapshot, module_name=__name__)
locations, schema_sql, initialize = STORE.locations, STORE.schema_sql, STORE.initialize
snapshot, verified_snapshot, backup = STORE.snapshot, STORE.verified_snapshot, STORE.backup
backup_inventory, prune, restore = STORE.backup_inventory, STORE.prune, STORE.restore
read, status = STORE.read, STORE.status


def draft(value):
    """A submitted card or decision in canonical form (every field present, missing ones null)."""
    require(isinstance(value, dict), "A draft must be an object")
    if "card_id" in value:
        require(set(value) <= set(DRAFT_DECISION) and set(DRAFT_DECISION) <= set(value),
                "A decision names exactly: " + ", ".join(DRAFT_DECISION))
        return {"entry": "decision", **{name: value[name] for name in DRAFT_DECISION}}
    require(set(value) <= set(DRAFT_CARD) and {"question", "answer", "claims"} <= set(value),
            "A card needs question, answer and claims, and only: " + ", ".join(DRAFT_CARD))
    claims = value["claims"]
    require(isinstance(claims, list) and 1 <= len(claims) <= MAX_CLAIMS,
            f"A card rests on 1 to {MAX_CLAIMS} quoted claims")
    for claim in claims:
        require(isinstance(claim, dict) and set(claim) == set(DRAFT_CLAIM),
                "A claim names exactly: " + ", ".join(DRAFT_CLAIM))
    return {"entry": "card", **{name: value.get(name) for name in DRAFT_CARD},
            "claims": [{name: claim[name] for name in DRAFT_CLAIM} for claim in claims]}


def _reading():
    from tools.context_index import cards as reading
    return reading


def _located(root, claims):
    """Each draft claim with its stored coordinates, found in the fresh index's text now."""
    from tools.context_index.context_index import IndexError_
    try:
        return _reading().locate(root, claims)
    except (IndexError_, OSError, sqlite3.Error) as error:
        raise contract.ReviewError(str(error)) from error


def _accepted_learning(root, learning_id):
    from tools.review_events import learnings
    current = learnings.read(root)
    require(current is not None, "Agent-learning store is missing; a card cannot cite a learning")
    require(learning_id in current.by_id, "learning_id names an unknown learning")
    require(current.disposition(learning_id) == "accepted",
            "Only an accepted learning can be promoted to a card; it is " + current.disposition(learning_id))


def _approvable(root, card):
    """An approval is refused for a card whose quoted sources do not verify in the fresh index now."""
    from tools.context_index.context_index import IndexError_
    try:
        problems = _reading().verify_for_approval(root, card)
    except (IndexError_, OSError, sqlite3.Error) as error:
        raise contract.ReviewError(str(error)) from error
    require(not problems, "The card does not verify against the live index: " + "; ".join(problems))


def _records(root, drafts, actor, ids, known):
    recorded_at = store.now()
    built, cards = [], dict(known)
    for value, new_id in zip(drafts, ids):
        if value["entry"] == "card":
            for claim in value["claims"]:
                _text(claim["locator"], "locator")
                _text(claim["quote"], "quote")
            if value["learning_id"] is not None:
                _accepted_learning(root, value["learning_id"])
            record = {**value, "card_id": new_id["card"], "claims": _located(root, value["claims"]),
                      "actor": actor, "recorded_at": recorded_at}
            record = {name: record[name] for name in CARD_FIELDS}
            cards[record["card_id"]] = record
        else:
            target = cards.get(value["card_id"])
            if value["decision"] == "approved" and target is not None:
                _approvable(root, target)
            record = {**value, "decision_id": new_id["decision"], "actor": actor, "recorded_at": recorded_at}
            record = {name: record[name] for name in DECISION_FIELDS}
        built.append(record)
    return built


def append(root, drafts, actor, request_id, expected_state=None):
    """Record ``drafts`` (see ``draft``) in one transaction; all or none."""
    drafts, input_hash, home, db, backups = STORE.prepare_append(
        root, drafts, actor, request_id, expected_state,
        max_records=MAX_RECORDS, item_noun="entries", normalize_draft=draft)
    with store.writer_lock(home), closing(store.connect(db, write=True)) as connection:
        state, existing = inspect(connection)
        prior = STORE.idempotent_append(connection, state, actor=actor, request_id=request_id, input_hash=input_hash)
        if prior is not None:
            return prior
        require(expected_state is None or state["state_token"] == expected_state,
                "Stale state token; re-read status before writing")
        require(state["entries"] + len(drafts) <= MAX_ENTRIES,
                f"The store is full ({MAX_ENTRIES} entries); an operator must back it up and plan a successor")
        ids = []
        for number in range(len(drafts)):
            digest = hashlib.sha256(f"{state['store_id']}:{request_id}:{number}".encode()).hexdigest()[:20]
            ids.append({"card": "crd-" + digest, "decision": "dec-" + digest})
        cards, history = replay(existing)
        incoming = _records(root, drafts, actor, ids, cards)
        replay(incoming, cards, history)
        return STORE.commit_batch(
            root, connection, db, backups, state, incoming, actor=actor, request_id=request_id,
            input_hash=input_hash, start_sequence=state["entries"], id_of=entry_id)


# ---------------------------------------------------------------------------------------------- command line

def _json_option(text):
    return sqlite_store.json_option(text, "--claim")


def _receipt(result):
    """The bounded write receipt: identifiers and state, never the submitted text."""
    keep = ("command", "idempotent", "store_id", "revision", "entries", "cards", "state_token",
            "entry_ids", "committed_revision")
    return {name: result[name] for name in keep if name in result}


def _propose_draft(args):
    question, answer = args.question, args.answer
    if args.from_learning is not None:
        from tools.review_events import learnings
        current = learnings.read(args.root)
        require(current is not None and args.from_learning in current.by_id,
                "--from-learning names an unknown learning")
        summary = current.by_id[args.from_learning]
        if summary["kind"] == "question":
            question = question or summary["summary"]
        else:
            answer = answer or summary["summary"]
    require(question and answer, "A card needs --question and --answer (or --from-learning)")
    return {"question": question, "answer": answer, "learning_id": args.from_learning,
            "claims": [_json_option(item) for item in args.claim]}


def _mutate(args):
    if args.command == "propose":
        drafts = [_propose_draft(args)]
    else:
        drafts = [{"card_id": args.card_id, "reason": args.reason,
                   "decision": "approved" if args.command == "approve" else "retired"}]
    return _receipt(append(args.root, drafts, args.actor, args.request_id, args.expected_state))


def main(argv=None):
    parser, sub = sqlite_store.common_parser(__doc__)
    listing = sub.add_parser("list", allow_abbrev=False, help="List cards with their state (all states, for operators)")
    listing.add_argument("--status", default="all", help="all (default) or one of " + ", ".join(STATES))
    listing.add_argument("--text", help="Literal case-insensitive match in question and answer")
    listing.add_argument("--limit", type=int, default=10)
    listing.add_argument("--after", type=int, default=0)
    propose = sub.add_parser("propose", allow_abbrev=False,
                             help="Propose a card; its quotes must be in the fresh index now")
    propose.add_argument("--question")
    propose.add_argument("--answer")
    propose.add_argument("--claim", action="append", default=[], metavar="JSON",
                         help='{"locator":"path#anchor","quote":"exact text as get returns it"}; repeatable')
    propose.add_argument("--from-learning", metavar="LEARNING_ID",
                         help="Promote an accepted agent learning: its summary is the question (kind question) "
                              "or the answer (any other kind) unless given; the card records the learning")
    approve = sub.add_parser("approve", allow_abbrev=False, help="Approve a proposed card (it must verify now)")
    approve.add_argument("card_id")
    retire = sub.add_parser("retire", allow_abbrev=False, help="Retire a proposed or approved card (final)")
    retire.add_argument("card_id")
    for command in (propose, approve, retire):
        command.add_argument("--actor", required=True)
        command.add_argument("--request-id", required=True)
        command.add_argument("--expected-state", help="Refuse unless the store is at this state token")
    for command in (approve, retire):
        command.add_argument("--reason", required=True)
    sqlite_store.add_backup_commands(sub)
    args = parser.parse_args(argv)
    return sqlite_store.run_cli(
        sys.modules[__name__], args, program="cards", notice=NOTICE, min_receipt_chars=MIN_RECEIPT_CHARS,
        mutations=("propose", "approve", "retire"),
        query_fn=lambda current, a: current.query(status=a.status, text=a.text, limit=a.limit, after=a.after),
        mutate_fn=_mutate)


if __name__ == "__main__":
    sys.exit(main())
