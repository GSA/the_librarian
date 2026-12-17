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

from contextlib import closing
from datetime import date
import hashlib
from pathlib import Path
import re
import sqlite3
import sys

from tools.review_events import event_store as store, review_events as contract, sqlite_store
from tools.review_events.event_history import fingerprint, require, validate_actor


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

def contract_hash():
    return fingerprint({"contract": CONTRACT, "ddl": DDL, "kinds": KINDS, "record": RECORD_FIELDS,
                        "limits": LIMITS, "bounds": [MAX_SUCCESSORS, MAX_RECORDS]})


def inspect(connection):
    """``(state, records)`` after checking structure, both hash chains and every record."""
    metadata, revision, records, head_hash, batch_head_hash = STORE.inspect_chain(
        connection, triggers=TRIGGERS, table="declarations", noun="Declaration", id_column="validity_id")
    active = replay(records)
    state = STORE.build_state(metadata, revision, head_hash, batch_head_hash,
                              {"records": len(records), "declared_receipts": len(active)})
    return state, records


STORE = sqlite_store.SqliteStore(
    directory="validity", db_name=DB_NAME, application_id=APPLICATION_ID, schema=SCHEMA, ddl=DDL,
    authority=AUTHORITY, label="Document-validity", contract_hash=contract_hash, inspect=inspect,
    snapshot_cls=Snapshot, module_name=__name__)
locations, schema_sql, initialize = STORE.locations, STORE.schema_sql, STORE.initialize
snapshot, verified_snapshot, backup = STORE.snapshot, STORE.verified_snapshot, STORE.backup
backup_inventory, prune, restore = STORE.backup_inventory, STORE.prune, STORE.restore
read, status = STORE.read, STORE.status
_exact = sqlite_store.exact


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
    drafts, input_hash, home, db, backups = STORE.prepare_append(
        root, drafts, actor, request_id, expected_state,
        max_records=MAX_RECORDS, item_noun="declarations", normalize_draft=draft, state_required=True)
    with store.writer_lock(home), closing(store.connect(db, write=True)) as connection:
        state, existing = inspect(connection)
        prior = STORE.idempotent_append(
            connection, state, actor=actor, request_id=request_id, input_hash=input_hash,
            table="declarations", id_column="validity_id", ids_key="validity_ids")
        if prior is not None:
            return prior
        require(state["state_token"] == expected_state, "Stale state token; re-read status before writing")
        ids = ["val-" + hashlib.sha256(f"{state['store_id']}:{request_id}:{n}".encode()).hexdigest()[:20]
               for n in range(len(drafts))]
        incoming = _records(root, drafts, actor, ids)
        replay(incoming, replay(existing), {record["validity_id"] for record in existing})
        return STORE.commit_batch(
            root, connection, db, backups, state, incoming, actor=actor, request_id=request_id,
            input_hash=input_hash, start_sequence=state["records"], id_of=lambda r: r["validity_id"],
            table="declarations", id_column="validity_id", ids_key="validity_ids")


# ---------------------------------------------------------------------------------------------- command line

def _write_receipt(result):
    """The bounded write receipt: identifiers and state, never the submitted text or backup paths."""
    keep = ("command", "idempotent", "store_id", "revision", "records", "declared_receipts", "state_token",
            "validity_ids", "committed_revision")
    value = {name: result[name] for name in keep if name in result}
    if result.get("backup"):
        value["backup_revision"] = result["backup"]["revision"]
    return value


def _mutate(args):
    if args.command == "intake":
        drafts = validity_file(contract.read_json(args.input)[0])
    elif args.command == "declare":
        drafts = [{"kind": "declare", "receipt_id": args.receipt, "effective_from": args.effective_from,
                   "effective_to": args.effective_to, "superseded_by": args.superseded_by,
                   "reason": args.reason, "source_receipt_id": args.source_receipt}]
    else:
        drafts = [{"kind": "clear", "receipt_id": args.receipt, "reason": args.reason}]
    return _write_receipt(append(args.root, drafts, args.actor, args.request_id, args.expected_state))


def main(argv=None):
    parser, sub = sqlite_store.common_parser(__doc__)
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
    sqlite_store.add_backup_commands(sub)
    args = parser.parse_args(argv)
    return sqlite_store.run_cli(
        sys.modules[__name__], args, program="validity", notice=NOTICE, min_receipt_chars=MIN_RECEIPT_CHARS,
        mutations=("declare", "clear", "intake"),
        query_fn=lambda current, a: current.query(receipt=a.receipt, status=a.status, limit=a.limit, after=a.after),
        mutate_fn=_mutate)


if __name__ == "__main__":
    sys.exit(main())
