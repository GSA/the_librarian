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

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import uuid

from tools import backups as snapshots, durable
from tools.durable import fsync_directory
from tools.review_events import event_store as store, review_events as contract
from tools.review_events.event_history import (
    canonical, fingerprint, require, validate_actor, validate_request,
)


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


def _exact(value, fields, name):
    require(isinstance(value, dict) and set(value) == set(fields),
            f"{name} must contain exactly: {', '.join(fields)}")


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

def locations(root, *, allow_missing=False):
    review_home = store.locations(root, allow_missing=allow_missing)[0]
    home = contract.safe_path(review_home / "cards")
    return home, home / DB_NAME, home / "backups"


def schema_sql():
    return f"PRAGMA application_id={APPLICATION_ID};\nPRAGMA user_version={SCHEMA};\n{DDL}"


def contract_hash():
    return fingerprint({"contract": CONTRACT, "ddl": DDL, "decisions": DECISIONS, "card": CARD_FIELDS,
                        "decision": DECISION_FIELDS, "claim": CLAIM_FIELDS, "limits": LIMITS,
                        "bounds": [MAX_CLAIMS, MAX_RECORDS]})


def inspect(connection):
    """``(state, records)`` after checking structure, both hash chains and every record."""
    require(connection.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID, "Not an answer-card store")
    require(connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA, "Unsupported store version")
    require([r[0] for r in connection.execute("PRAGMA integrity_check")] == ["ok"], "SQLite integrity check failed")
    require(not list(connection.execute("PRAGMA foreign_key_check")), "Foreign-key integrity check failed")
    metadata = dict(connection.execute("SELECT key,value FROM metadata"))
    require(set(metadata) == {"store_id", "created_at", "contract_hash", "authority"}, "Invalid store metadata")
    require(metadata["authority"] == AUTHORITY and metadata["contract_hash"] == contract_hash(),
            "Stored contract differs from installed contract; explicit migration required")
    require(str(uuid.UUID(metadata["store_id"])) == metadata["store_id"], "Invalid store identity")
    contract.timestamp(metadata["created_at"])
    for name, sql in TRIGGERS.items():
        row = connection.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
        require(row is not None and row[0] == sql, "Append-only trigger missing or changed")
    batches = [dict(r) for r in connection.execute("SELECT * FROM batches ORDER BY revision")]
    rows = [dict(r) for r in connection.execute("SELECT * FROM entries ORDER BY sequence")]
    previous, records, members = "", [], {}
    for sequence, row in enumerate(rows, 1):
        require(row["sequence"] == sequence and row["previous_hash"] == previous, "Broken entry hash chain")
        record = json.loads(row["payload"], object_pairs_hook=contract.pairs)
        require(isinstance(record, dict) and row["payload"] == canonical(record)
                and row["payload_hash"] == fingerprint(record), "Entry payload hash mismatch")
        check_record(record)
        require(row["entry_id"] == entry_id(record), "Entry ID mismatch")
        require(row["entry_hash"] == fingerprint({k: v for k, v in row.items() if k != "entry_hash"}),
                "Entry chain integrity mismatch")
        previous = row["entry_hash"]
        records.append(record)
        members.setdefault(row["revision"], []).append(record)
    require(len(records) <= MAX_ENTRIES, "Store exceeds its entry bound")
    previous_batch = ""
    for revision, batch in enumerate(batches, 1):
        require(batch["revision"] == revision and batch["previous_hash"] == previous_batch, "Broken batch chain")
        require(batch["batch_hash"] == fingerprint({k: v for k, v in batch.items() if k != "batch_hash"}),
                "Batch hash mismatch")
        validate_actor(batch["actor"])
        validate_request(batch["request_id"])
        contract.timestamp(batch["committed_at"])
        recorded = members.get(revision, [])
        require(len(recorded) == batch["record_count"], "Batch record count mismatch")
        require(all(record["actor"] == batch["actor"] for record in recorded),
                "Entry actor differs from batch attribution")
        previous_batch = batch["batch_hash"]
    require(set(members) <= set(range(1, len(batches) + 1)), "Entry references an invalid batch")
    _, history = replay(records)
    counts = {name: 0 for name in STATES}
    for versions in history.values():
        counts[versions[-1]["decision"] if versions else "proposed"] += 1
    state = {"store_id": metadata["store_id"], "revision": len(batches), "entries": len(records),
             "cards": len(history), "by_status": counts, "head_hash": previous,
             "batch_head_hash": previous_batch, "authority": AUTHORITY, "contract_hash": metadata["contract_hash"]}
    state["state_token"] = fingerprint(state)
    return state, records


def initialize(root):
    home, db, backups = locations(root)
    with store.writer_lock(home):
        require(not db.exists(), "Store already exists; init never overwrites history")
        temporary = home / ("init-" + uuid.uuid4().hex + ".partial")
        store.reserve(temporary)
        try:
            with closing(sqlite3.connect(temporary, isolation_level=None)) as connection:
                connection.execute("PRAGMA journal_mode=DELETE")
                connection.execute("PRAGMA synchronous=FULL")
                connection.executescript(schema_sql())
                metadata = {"store_id": str(uuid.uuid4()), "created_at": store.now(),
                            "contract_hash": contract_hash(), "authority": AUTHORITY}
                connection.executemany("INSERT INTO metadata VALUES (?,?)", metadata.items())
                connection.row_factory = sqlite3.Row
                state = inspect(connection)[0]
                initial = snapshot(connection, backups, "init")
            store.seal(temporary)
            os.replace(temporary, db)
            fsync_directory(home)
            return {"command": "init", **state, "backup": initial}
        finally:
            if temporary.exists():
                temporary.unlink()


def read(root):
    """The validated ``Snapshot``, or None when no card store was initialized."""
    _, db, _ = locations(root)
    if not db.exists():
        return None
    try:
        with closing(store.connect(db)) as connection:
            connection.execute("BEGIN")
            return Snapshot(*inspect(connection))
    except contract.ReviewError:
        raise
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RecursionError) as error:
        raise contract.ReviewError("Cannot read validated answer-card store: " + type(error).__name__) from error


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
    validate_actor(actor)
    validate_request(request_id)
    require(isinstance(drafts, list) and 1 <= len(drafts) <= MAX_RECORDS,
            f"A request records 1 to {MAX_RECORDS} entries")
    drafts = [draft(value) for value in drafts]
    require(expected_state is None or isinstance(expected_state, str) and HASH.fullmatch(expected_state) is not None,
            "expected_state must be a state token")
    input_hash = fingerprint(drafts)
    home, db, backups = locations(root)
    require(db.exists(), "Answer-card store is missing; run init first")
    with store.writer_lock(home), closing(store.connect(db, write=True)) as connection:
        state, existing = inspect(connection)
        prior = connection.execute("SELECT * FROM batches WHERE request_id=?", (request_id,)).fetchone()
        if prior is not None:
            require(prior["actor"] == actor and prior["input_hash"] == input_hash,
                    "Request ID reused with a different actor or payload")
            ids = [row[0] for row in connection.execute(
                "SELECT entry_id FROM entries WHERE revision=? ORDER BY sequence", (prior["revision"],))]
            return {"command": "append", "idempotent": True, **state, "committed_revision": prior["revision"],
                    "entry_ids": ids, "backup": None, "retention": None}
        require(expected_state is None or state["state_token"] == expected_state,
                "Stale state token; re-read status before writing")
        require(state["entries"] + len(drafts) <= MAX_ENTRIES,
                f"The store is full ({MAX_ENTRIES} entries); an operator must back it up and plan a successor")
        ids = []
        for number, _ in enumerate(drafts):
            digest = hashlib.sha256(f"{state['store_id']}:{request_id}:{number}".encode()).hexdigest()[:20]
            ids.append({"card": "crd-" + digest, "decision": "dec-" + digest})
        cards, history = replay(existing)
        incoming = _records(root, drafts, actor, ids, cards)
        replay(incoming, cards, history)
        taken, retention = snapshots.daily_snapshot(
            backups, store_id=state["store_id"], take=lambda: snapshot(connection, backups, "daily"),
            verify=verified_snapshot, errors=(contract.ReviewError,),
            days=contract.policy.backup_retention_days(root))
        committed = False
        try:
            connection.execute("BEGIN IMMEDIATE")
            require(connection.execute("SELECT count(*) FROM batches").fetchone()[0] == state["revision"],
                    "Store changed outside the writer lock")
            revision = state["revision"] + 1
            batch = {"revision": revision, "request_id": request_id, "actor": actor, "committed_at": store.now(),
                     "input_hash": input_hash, "record_count": len(incoming),
                     "previous_hash": state["batch_head_hash"]}
            batch["batch_hash"] = fingerprint(batch)
            connection.execute("INSERT INTO batches VALUES (?,?,?,?,?,?,?,?)", tuple(batch.values()))
            previous = state["head_hash"]
            for sequence, record in enumerate(incoming, state["entries"] + 1):
                row = {"sequence": sequence, "entry_id": entry_id(record), "revision": revision,
                       "payload": canonical(record), "payload_hash": fingerprint(record), "previous_hash": previous}
                row["entry_hash"] = fingerprint(row)
                connection.execute("INSERT INTO entries VALUES (?,?,?,?,?,?,?)", tuple(row.values()))
                previous = row["entry_hash"]
            connection.execute("COMMIT")
            committed = True
            store.seal(db)
        except (OSError, sqlite3.Error, contract.ReviewError) as error:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            if committed:
                raise contract.ReviewError(
                    f"Write committed at revision {revision}, but post-commit durability failed. "
                    "Do not resubmit as a new request; retry the same request or run backup.") from error
            raise
        state = inspect(connection)[0]
        return {"command": "append", "idempotent": False, **state, "entry_ids": [entry_id(r) for r in incoming],
                "backup": taken, "retention": retention}


def snapshot(connection, backups, reason):
    state = inspect(connection)[0]
    store.private_directory(backups)
    name = f"{state['store_id']}-r{state['revision']:08d}-{reason}-{uuid.uuid4().hex}"
    final, temporary, receipt = (backups / (name + suffix) for suffix in (".sqlite3", ".partial", ".json"))
    store.reserve(temporary)
    try:
        with closing(sqlite3.connect(temporary)) as target:
            connection.backup(target)
        with closing(store.connect(temporary)) as target:
            require(inspect(target)[0] == state, "Backup does not match committed store")
        store.seal(temporary)
        record = {"backup_version": 1, "created_at": snapshots.utcnow().isoformat(), "reason": reason,
                  "database": final.name, "sha256": store.file_hash(temporary),
                  "bytes": temporary.stat().st_size, "state": state}
        os.replace(temporary, final)
        fsync_directory(backups)
        durable.write_new_private(receipt, (canonical(record) + "\n").encode("utf-8"))
        fsync_directory(backups)
        return {"snapshot": str(final), "receipt": str(receipt), "revision": state["revision"]}
    finally:
        if temporary.exists():
            temporary.unlink()


def verified_snapshot(path):
    path = store.private_file(path)
    require(path.suffix == ".sqlite3", "Snapshot must be a SQLite file")
    record, _ = contract.read_json(store.private_file(path.with_suffix(".json")))
    require(isinstance(record, dict) and set(record) == snapshots.RECEIPT_FIELDS
            and record["backup_version"] == 1 and record["database"] == path.name, "Invalid backup receipt")
    contract.timestamp(record["created_at"])
    require(path.stat().st_size == record["bytes"] and store.file_hash(path) == record["sha256"],
            "Snapshot bytes differ from backup receipt")
    with closing(store.connect(path)) as connection:
        require(inspect(connection)[0] == record["state"], "Snapshot state differs from receipt")
    return record["state"]


def backup(root):
    home, db, backups = locations(root)
    with store.writer_lock(home), closing(store.connect(db)) as connection:
        return {"command": "backup", **snapshot(connection, backups, "manual")}


def backup_inventory(root):
    return snapshots.inventory(locations(root)[2])


def prune(root, *, apply=False):
    """Operator prune: newest verified snapshot per UTC day inside the window; dry run by default."""
    home, db, backups = locations(root)
    require(db.exists(), "Answer-card store is missing; run init first")
    with store.writer_lock(home), closing(store.connect(db)) as connection:
        store_id = inspect(connection)[0]["store_id"]
        return snapshots.prune(backups, store_id=store_id, verify=verified_snapshot,
                               errors=(contract.ReviewError,), days=contract.policy.backup_retention_days(root),
                               apply=apply, thin=True)


def restore(root, source, expected_state=None):
    """Replace the store with a verified snapshot of the same lineage (a pre-restore backup is kept)."""
    source = store.private_file(source)
    source_state = verified_snapshot(source)
    home, db, backups = locations(root)
    require(source != db, "Restore source cannot be the live store")
    with store.writer_lock(home):
        safety = None
        if db.exists():
            with closing(store.connect(db)) as connection:
                state = inspect(connection)[0]
                require(expected_state == state["state_token"], "Replacing a store requires its current --expected-state")
                require(source_state["store_id"] == state["store_id"], "Cannot replace a different store lineage")
                safety = snapshot(connection, backups, "pre-restore")
        else:
            require(expected_state is None, "Absent store must not have replacement expectations")
        temporary = home / ("restore-" + uuid.uuid4().hex + ".partial")
        store.reserve(temporary)
        try:
            with closing(store.connect(source)) as original, closing(sqlite3.connect(temporary)) as target:
                original.backup(target)
            with closing(store.connect(temporary)) as restored:
                require(inspect(restored)[0] == source_state, "Restored state differs from snapshot")
            store.seal(temporary)
            for suffix in ("-wal", "-shm", "-journal"):
                require(not Path(str(db) + suffix).exists(), "SQLite sidecar present; stop and recover explicitly")
            os.replace(temporary, db)
            fsync_directory(home)
            return {"command": "restore", **source_state, "safety_backup": safety}
        finally:
            if temporary.exists():
                temporary.unlink()


def status(root):
    current = read(root)
    require(current is not None, "Answer-card store is missing; run init first")
    return {"command": "status", **current.state}


# ---------------------------------------------------------------------------------------------- command line

def _json_option(text):
    try:
        return json.loads(text, object_pairs_hook=contract.pairs)
    except ValueError as error:
        raise contract.ReviewError("--claim must be a JSON object: " + str(error)) from error


def _receipt(result):
    """The bounded write receipt: identifiers and state, never the submitted text."""
    keep = ("command", "idempotent", "store_id", "revision", "entries", "cards", "state_token",
            "entry_ids", "committed_revision")
    return {name: result[name] for name in keep if name in result}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=contract.ROOT)
    parser.add_argument("--max-chars", type=int, default=60000)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "status", "backup"):
        sub.add_parser(name, allow_abbrev=False)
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
    restore_command = sub.add_parser("restore", allow_abbrev=False)
    restore_command.add_argument("snapshot", type=Path)
    restore_command.add_argument("--expected-state")
    verify = sub.add_parser("verify-backup", allow_abbrev=False)
    verify.add_argument("snapshot", type=Path)
    args = parser.parse_args(argv)
    try:
        require(1 <= args.max_chars <= 1000000, "Output budget must be 1-1000000 characters")
        if args.command in ("init", "propose", "approve", "retire", "backup", "restore"):
            require(args.max_chars >= MIN_RECEIPT_CHARS,
                    f"Mutations require a receipt budget of at least {MIN_RECEIPT_CHARS}")
        if args.command == "init":
            result = initialize(args.root)
        elif args.command == "status":
            result = status(args.root)
        elif args.command == "list":
            current = read(args.root)
            require(current is not None, "Answer-card store is missing; run init first")
            result = {"command": "list", **current.query(status=args.status, text=args.text,
                                                         limit=args.limit, after=args.after)}
        elif args.command == "backup":
            result = backup(args.root)
        elif args.command == "verify-backup":
            result = {"command": "verify-backup", **verified_snapshot(args.snapshot)}
        elif args.command == "restore":
            result = restore(args.root, args.snapshot, args.expected_state)
        else:
            if args.command == "propose":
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
                drafts = [{"question": question, "answer": answer, "learning_id": args.from_learning,
                           "claims": [_json_option(item) for item in args.claim]}]
            else:
                drafts = [{"card_id": args.card_id, "reason": args.reason,
                           "decision": "approved" if args.command == "approve" else "retired"}]
            result = _receipt(append(args.root, drafts, args.actor, args.request_id, args.expected_state))
        output = canonical({"notice": NOTICE, **result}) + "\n"
        require(len(output) <= args.max_chars, "Complete output exceeds budget; no fields were truncated")
        sys.stdout.write(output)
        return 0
    except (contract.ReviewError, OSError, sqlite3.Error, ValueError, KeyError, TypeError, RecursionError) as error:
        message = str(error) if isinstance(error, (contract.ReviewError, ValueError)) else type(error).__name__
        print("cards: " + message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
