#!/usr/bin/env python3
"""Append-only document validity: when a receipt's text is effective, and what replaced it.

A declaration says one catalog receipt (an immutable edition of a document) is effective from and/or
through a date and, once it ends, which receipts succeed it. Declarations are appended through this
module's CLI or a ``document-validity-v1`` file, never edited: a later declaration for the same receipt
replaces the earlier one at read time, and a ``clear`` withdraws it; every earlier entry stays in the
hash chain. Nothing here edits a rendition, a review, a correction or the index, so recording needs no
rebuild. Retrieval evaluates the declarations against an ``as_of`` date when text is read
(``tools/context_index/validity.py``); stored dates are facts a reviewer declared, never today's answer.

The store sits beside the claim corrections (``<review_events_home>/validity``) for the same reasons
they have their own: a new review-event kind would change the review-event contract hash every store
pins, and a review-event append changes the review state Docling selections bind.
"""

import argparse
from contextlib import closing
from datetime import date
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
APPLICATION_ID = 0x4C525659
CONTRACT = "document-validity-v1"
AUTHORITY = "document-validity-only"
DB_NAME = "validity.sqlite3"
DDL = """
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE batches(
 revision INTEGER PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, actor TEXT NOT NULL,
 committed_at TEXT NOT NULL, input_hash TEXT NOT NULL, record_count INTEGER NOT NULL CHECK(record_count>0),
 previous_hash TEXT NOT NULL, batch_hash TEXT NOT NULL);
CREATE TABLE declarations(
 sequence INTEGER PRIMARY KEY, validity_id TEXT NOT NULL UNIQUE,
 revision INTEGER NOT NULL REFERENCES batches(revision), payload TEXT NOT NULL,
 payload_hash TEXT NOT NULL, previous_hash TEXT NOT NULL, entry_hash TEXT NOT NULL);
CREATE INDEX declarations_revision ON declarations(revision);
CREATE TRIGGER immutable_metadata_update BEFORE UPDATE ON metadata BEGIN SELECT RAISE(ABORT,'append-only store'); END;
CREATE TRIGGER immutable_metadata_delete BEFORE DELETE ON metadata BEGIN SELECT RAISE(ABORT,'append-only store'); END;
CREATE TRIGGER immutable_batches_update BEFORE UPDATE ON batches BEGIN SELECT RAISE(ABORT,'append-only store'); END;
CREATE TRIGGER immutable_batches_delete BEFORE DELETE ON batches BEGIN SELECT RAISE(ABORT,'append-only store'); END;
CREATE TRIGGER immutable_declarations_update BEFORE UPDATE ON declarations BEGIN SELECT RAISE(ABORT,'append-only store'); END;
CREATE TRIGGER immutable_declarations_delete BEFORE DELETE ON declarations BEGIN SELECT RAISE(ABORT,'append-only store'); END;
"""
TRIGGERS = {name: sql for sql, name in re.findall(r"^(CREATE TRIGGER (\w+) .*? END);$", DDL, re.M)}
NOTICE = ("Agent- or operator-declared validity windows and successors, not source verification or "
          "operational acceptance. They mark indexed text as expired or not yet effective at an as_of date; "
          "they never change or hide it. Authorized local use only.")

KINDS = ("declare", "clear")
RECORD_FIELDS = ("validity_id", "kind", "receipt_id", "effective_from", "effective_to", "superseded_by",
                 "reason", "source_receipt_id", "actor", "recorded_at")
DRAFT_FIELDS = ("kind", "receipt_id", "effective_from", "effective_to", "superseded_by", "reason",
                "source_receipt_id")
LIMITS = {"reason": 1000}
MAX_SUCCESSORS = 16
MAX_RECORDS = 100
MIN_RECEIPT_CHARS = 8000  # the bounded write receipt of a full batch (100 IDs, state, backup names) always fits
ID = re.compile(r"val-[a-f0-9]{20}")
RECEIPT = re.compile(r"D[1-9][0-9]*")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
HASH = re.compile(r"[a-f0-9]{64}")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
FILE_SCHEMA = "document-validity-v1"


def parse_date(value, name):
    """The calendar date of ``value`` (YYYY-MM-DD), or a refusal naming ``name``."""
    require(isinstance(value, str) and DATE.fullmatch(value) is not None, f"{name} must be a date (YYYY-MM-DD)")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise contract.ReviewError(f"{name} is not a calendar date") from error


def _receipt(value, name):
    require(isinstance(value, str) and RECEIPT.fullmatch(value) is not None, f"{name} must be a receipt ID (D1, D2, ...)")


def check_record(record):
    """One stored record, on its own; ``replay`` checks it against the history."""
    require(isinstance(record, dict) and set(record) == set(RECORD_FIELDS),
            "Validity record must contain exactly: " + ", ".join(RECORD_FIELDS))
    require(isinstance(record["validity_id"], str) and ID.fullmatch(record["validity_id"]) is not None,
            "Invalid validity_id")
    require(record["kind"] in KINDS, "kind must be one of " + ", ".join(KINDS))
    _receipt(record["receipt_id"], "receipt_id")
    reason = record["reason"]
    require(isinstance(reason, str) and reason.strip() and CONTROL.search(reason) is None
            and len(reason) <= LIMITS["reason"],
            f"reason must be nonempty text of at most {LIMITS['reason']} characters without control characters")
    require(record["source_receipt_id"] is None or isinstance(record["source_receipt_id"], str)
            and RECEIPT.fullmatch(record["source_receipt_id"]) is not None, "Invalid source_receipt_id")
    validate_actor(record["actor"])
    contract.timestamp(record["recorded_at"])
    successors = record["superseded_by"]
    require(isinstance(successors, list) and len(set(successors)) == len(successors) <= MAX_SUCCESSORS
            and all(isinstance(item, str) and RECEIPT.fullmatch(item) for item in successors),
            f"superseded_by must list at most {MAX_SUCCESSORS} distinct receipt IDs")
    require(record["receipt_id"] not in successors, "A receipt cannot supersede itself")
    first, last = record["effective_from"], record["effective_to"]
    if record["kind"] == "clear":
        require(first is None and last is None and not successors, "A clear record carries no dates or successors")
        return
    require(first is not None or last is not None, "A declaration needs effective_from, effective_to or both")
    start = None if first is None else parse_date(first, "effective_from")
    end = None if last is None else parse_date(last, "effective_to")
    require(start is None or end is None or start <= end, "effective_from is after effective_to")
    require(not successors or end is not None,
            "superseded_by needs effective_to: the last day the receipt is effective before its successors apply")


def _reaches(active, start, goal):
    """Whether ``goal`` is reachable from receipt ``start`` through declared successors."""
    pending, seen = [start], set()
    while pending:
        node = pending.pop()
        if node == goal:
            return True
        if node not in seen:
            seen.add(node)
            pending.extend(active.get(node, {}).get("superseded_by", ()))
    return False


def replay(records, active=None, seen=None):
    """Validate ``records`` in order after an already validated history; returns the active map.

    ``active`` maps a receipt to the declaration that currently determines its validity; a ``clear``
    removes it. A declaration may not create a successor cycle.
    """
    active = dict(active or {})
    seen = set(seen or ())
    for record in records:
        check_record(record)
        require(record["validity_id"] not in seen, "Duplicate validity ID")
        seen.add(record["validity_id"])
        receipt = record["receipt_id"]
        if record["kind"] == "clear":
            require(receipt in active, "Nothing to clear: no active validity declaration for " + receipt)
            del active[receipt]
            continue
        for successor in record["superseded_by"]:
            require(not _reaches(active, successor, receipt),
                    f"{receipt} superseded by {successor} would make a successor cycle")
        active[receipt] = record
    return active


class Snapshot:
    """One validated history: records in store order and the declaration active for each receipt."""

    def __init__(self, state, records):
        self.state, self.records = state, records
        self.active = replay(records)

    def query(self, *, receipt=None, status="active", limit=25, after=0):
        require(type(limit) is int and 1 <= limit <= 100, "limit must be an integer from 1 to 100")
        require(type(after) is int and after >= 0, "after must be a nonnegative sequence")
        require(status in ("active", "all"), "status must be active or all")
        require(receipt is None or isinstance(receipt, str) and RECEIPT.fullmatch(receipt) is not None,
                "receipt must be an exact receipt ID")
        matches = []
        for sequence, record in enumerate(self.records, 1):
            current = self.active.get(record["receipt_id"]) is record
            if receipt is not None and record["receipt_id"] != receipt or status == "active" and not current:
                continue
            matches.append({"sequence": sequence, "status": "active" if current else "historical", "record": record})
        selected = [match for match in matches if match["sequence"] > after][:limit]
        remaining = sum(match["sequence"] > after for match in matches)
        return {"state": dict(self.state), "records": selected, "count": len(selected),
                "total_matching": len(matches),
                "next_after": selected[-1]["sequence"] if remaining > len(selected) else None}


# ---------------------------------------------------------------------------------------------- storage

def locations(root, *, allow_missing=False):
    review_home = store.locations(root, allow_missing=allow_missing)[0]
    home = contract.safe_path(review_home / "validity")
    return home, home / DB_NAME, home / "backups"


def schema_sql():
    return f"PRAGMA application_id={APPLICATION_ID};\nPRAGMA user_version={SCHEMA};\n{DDL}"


def contract_hash():
    return fingerprint({"contract": CONTRACT, "ddl": DDL, "kinds": KINDS, "record": RECORD_FIELDS,
                        "limits": LIMITS, "bounds": [MAX_SUCCESSORS, MAX_RECORDS]})


def inspect(connection):
    """``(state, records)`` after checking structure, both hash chains and every record."""
    require(connection.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID,
            "Not a document-validity store")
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
    rows = [dict(r) for r in connection.execute("SELECT * FROM declarations ORDER BY sequence")]
    previous, records, members = "", [], {}
    for sequence, row in enumerate(rows, 1):
        require(row["sequence"] == sequence and row["previous_hash"] == previous, "Broken declaration hash chain")
        record = json.loads(row["payload"], object_pairs_hook=contract.pairs)
        require(isinstance(record, dict) and row["payload"] == canonical(record)
                and row["payload_hash"] == fingerprint(record)
                and row["validity_id"] == record.get("validity_id"), "Declaration payload hash mismatch")
        require(row["entry_hash"] == fingerprint({k: v for k, v in row.items() if k != "entry_hash"}),
                "Declaration chain integrity mismatch")
        previous = row["entry_hash"]
        records.append(record)
        members.setdefault(row["revision"], []).append(record)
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
                "Declaration actor differs from batch attribution")
        previous_batch = batch["batch_hash"]
    require(set(members) <= set(range(1, len(batches) + 1)), "Declaration references an invalid batch")
    active = replay(records)
    state = {"store_id": metadata["store_id"], "revision": len(batches), "records": len(records),
             "declared_receipts": len(active), "head_hash": previous, "batch_head_hash": previous_batch,
             "authority": AUTHORITY, "contract_hash": metadata["contract_hash"]}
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
    """The validated ``Snapshot``, or None when no validity store was initialized."""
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
        raise contract.ReviewError("Cannot read validated document-validity store: " + type(error).__name__) from error


def draft(value):
    """A submitted declaration in canonical form (every field present, missing ones null or empty)."""
    require(isinstance(value, dict) and set(value) <= set(DRAFT_FIELDS) and {"kind", "receipt_id", "reason"} <= set(value),
            "A declaration needs kind, receipt_id and reason, and only: " + ", ".join(DRAFT_FIELDS))
    result = {name: value.get(name) for name in DRAFT_FIELDS}
    result["superseded_by"] = list(value.get("superseded_by") or [])
    require(result["kind"] in KINDS, "kind must be one of " + ", ".join(KINDS))
    return result


def validity_file(value):
    """Drafts from a ``document-validity-v1`` file."""
    require(isinstance(value, dict) and set(value) <= {"schema", "declarations"}
            and value.get("schema") == FILE_SCHEMA, f"Validity file needs schema {FILE_SCHEMA}")
    items = value.get("declarations")
    require(isinstance(items, list) and 1 <= len(items) <= MAX_RECORDS,
            f"Validity file lists 1 to {MAX_RECORDS} declarations")
    return [draft(item) for item in items]


def _registered(root, receipt_ids):
    from tools.catalog import catalog_store as catalog
    try:
        catalog.receipt_metadata(root, sorted(receipt_ids))
    except catalog.CatalogError as error:
        raise contract.ReviewError(f"A cited receipt is not in the catalog: {error}") from error


def _records(root, drafts, actor, ids):
    """Stored records for ``drafts``; every receipt they name must be in the catalog."""
    recorded_at = store.now()
    named = set()
    for value in drafts:
        named.update(value["superseded_by"] if isinstance(value["superseded_by"], list) else ())
        named.update(item for item in (value["receipt_id"], value["source_receipt_id"]) if item is not None)
    _registered(root, {item for item in named if isinstance(item, str) and RECEIPT.fullmatch(item)})
    return [{**value, "validity_id": new_id, "actor": actor, "recorded_at": recorded_at}
            for value, new_id in zip(drafts, ids)]


def append(root, drafts, actor, request_id, expected_state):
    """Record ``drafts`` (see ``draft``) in one transaction; all or none."""
    validate_actor(actor)
    validate_request(request_id)
    require(isinstance(drafts, list) and 1 <= len(drafts) <= MAX_RECORDS,
            f"A request records 1 to {MAX_RECORDS} declarations")
    drafts = [draft(value) for value in drafts]
    require(isinstance(expected_state, str) and HASH.fullmatch(expected_state) is not None,
            "expected_state must be a state token")
    input_hash = fingerprint(drafts)
    home, db, backups = locations(root)
    require(db.exists(), "Document-validity store is missing; run init first")
    with store.writer_lock(home), closing(store.connect(db, write=True)) as connection:
        state, existing = inspect(connection)
        prior = connection.execute("SELECT * FROM batches WHERE request_id=?", (request_id,)).fetchone()
        if prior is not None:
            require(prior["actor"] == actor and prior["input_hash"] == input_hash,
                    "Request ID reused with a different actor or payload")
            ids = [row[0] for row in connection.execute(
                "SELECT validity_id FROM declarations WHERE revision=? ORDER BY sequence", (prior["revision"],))]
            return {"command": "append", "idempotent": True, **state, "committed_revision": prior["revision"],
                    "validity_ids": ids, "backup": None, "retention": None}
        require(state["state_token"] == expected_state, "Stale state token; re-read status before writing")
        ids = ["val-" + hashlib.sha256(f"{state['store_id']}:{request_id}:{n}".encode()).hexdigest()[:20]
               for n in range(len(drafts))]
        incoming = _records(root, drafts, actor, ids)
        replay(incoming, replay(existing), {record["validity_id"] for record in existing})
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
            for sequence, record in enumerate(incoming, state["records"] + 1):
                row = {"sequence": sequence, "validity_id": record["validity_id"], "revision": revision,
                       "payload": canonical(record), "payload_hash": fingerprint(record), "previous_hash": previous}
                row["entry_hash"] = fingerprint(row)
                connection.execute("INSERT INTO declarations VALUES (?,?,?,?,?,?,?)", tuple(row.values()))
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
        return {"command": "append", "idempotent": False, **state, "validity_ids": ids,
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
    require(db.exists(), "Document-validity store is missing; run init first")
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
    require(current is not None, "Document-validity store is missing; run init first")
    return {"command": "status", **current.state}


# ---------------------------------------------------------------------------------------------- command line

def _write_receipt(result):
    """The bounded write receipt: identifiers and state, never the submitted text or backup paths."""
    keep = ("command", "idempotent", "store_id", "revision", "records", "declared_receipts", "state_token",
            "validity_ids", "committed_revision")
    value = {name: result[name] for name in keep if name in result}
    if result.get("backup"):
        value["backup_revision"] = result["backup"]["revision"]
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=contract.ROOT)
    parser.add_argument("--max-chars", type=int, default=60000)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "status", "backup"):
        sub.add_parser(name, allow_abbrev=False)
    listing = sub.add_parser("list", allow_abbrev=False, help="List recorded validity declarations")
    listing.add_argument("--receipt", help="Only this receipt (D...)")
    listing.add_argument("--status", choices=("active", "all"), default="active",
                         help="active (the declaration in force per receipt, default) or all (full history)")
    listing.add_argument("--limit", type=int, default=25)
    listing.add_argument("--after", type=int, default=0)
    writes = []
    declare = sub.add_parser("declare", allow_abbrev=False,
                             help="Declare a receipt's effective window and successors (replaces its earlier declaration)")
    declare.add_argument("--receipt", required=True, help="Receipt (D...) of the document edition")
    declare.add_argument("--effective-from", help="First day the receipt is effective (YYYY-MM-DD)")
    declare.add_argument("--effective-to", help="Last day the receipt is effective (YYYY-MM-DD)")
    declare.add_argument("--superseded-by", action="append", default=[], metavar="RECEIPT",
                         help="Successor receipt (D...), at most 16; needs --effective-to")
    declare.add_argument("--source-receipt", help="Receipt of the document that states these dates")
    declare.add_argument("--reason", required=True, help="Why these dates and successors, and where they come from")
    writes.append(declare)
    clear = sub.add_parser("clear", allow_abbrev=False, help="Withdraw a receipt's validity declaration")
    clear.add_argument("--receipt", required=True)
    clear.add_argument("--reason", required=True)
    writes.append(clear)
    intake = sub.add_parser("intake", allow_abbrev=False,
                            help=f"Record a {FILE_SCHEMA} JSON file in one transaction")
    intake.add_argument("input", type=Path)
    writes.append(intake)
    for command in writes:
        command.add_argument("--actor", required=True)
        command.add_argument("--request-id", required=True)
        command.add_argument("--expected-state", required=True)
    restore_command = sub.add_parser("restore", allow_abbrev=False)
    restore_command.add_argument("snapshot", type=Path)
    restore_command.add_argument("--expected-state")
    verify = sub.add_parser("verify-backup", allow_abbrev=False)
    verify.add_argument("snapshot", type=Path)
    args = parser.parse_args(argv)
    try:
        require(1 <= args.max_chars <= 1000000, "Output budget must be 1-1000000 characters")
        if args.command in ("init", "declare", "clear", "intake", "backup", "restore"):
            # Refuse before any change: a committed write whose receipt cannot be printed is unreportable.
            require(args.max_chars >= MIN_RECEIPT_CHARS,
                    f"Mutations require a receipt budget of at least {MIN_RECEIPT_CHARS}")
        if args.command == "init":
            result = initialize(args.root)
        elif args.command == "status":
            result = status(args.root)
        elif args.command == "list":
            current = read(args.root)
            require(current is not None, "Document-validity store is missing; run init first")
            result = {"command": "list", **current.query(receipt=args.receipt, status=args.status,
                                                         limit=args.limit, after=args.after)}
        elif args.command == "backup":
            result = backup(args.root)
        elif args.command == "verify-backup":
            result = {"command": "verify-backup", **verified_snapshot(args.snapshot)}
        elif args.command == "restore":
            result = restore(args.root, args.snapshot, args.expected_state)
        else:
            if args.command == "intake":
                drafts = validity_file(contract.read_json(args.input)[0])
            elif args.command == "declare":
                drafts = [{"kind": "declare", "receipt_id": args.receipt, "effective_from": args.effective_from,
                           "effective_to": args.effective_to, "superseded_by": args.superseded_by,
                           "reason": args.reason, "source_receipt_id": args.source_receipt}]
            else:
                drafts = [{"kind": "clear", "receipt_id": args.receipt, "reason": args.reason}]
            result = _write_receipt(append(args.root, drafts, args.actor, args.request_id, args.expected_state))
        output = canonical({"notice": NOTICE, **result}) + "\n"
        require(len(output) <= args.max_chars, "Complete output exceeds budget; no fields were truncated")
        sys.stdout.write(output)
        return 0
    except (contract.ReviewError, OSError, sqlite3.Error, ValueError, KeyError, TypeError, RecursionError) as error:
        message = str(error) if isinstance(error, (contract.ReviewError, ValueError)) else type(error).__name__
        print("validity: " + message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
