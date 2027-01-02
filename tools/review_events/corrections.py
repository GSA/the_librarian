#!/usr/bin/env python3
"""Append-only claim corrections: correct, dispute, confirm or retract one quoted claim at an indexed
locator, citing a newer document, a meeting transcript or an answered question.

Corrections never edit renditions, reviews or earlier corrections. They live in their own small store
beside the review-event store (``<review_events_home>/corrections``) because a new review-event kind
would change the review-event contract hash every existing store pins, and because a review-event
append changes the review state Docling selections bind, forcing an index rebuild per correction.
Retrieval applies corrections at read time instead (``tools/context_index/corrections.py``).
"""

from datetime import date
import hashlib
from pathlib import Path
import re
import sys

from tools.review_events import event_store as store, review_events as contract, sqlite_store
from tools.review_events.event_history import fingerprint, require, validate_actor


SCHEMA = 1
APPLICATION_ID = 0x4C52434F
CONTRACT = "claim-correction-v1"
AUTHORITY = "claim-corrections-only"
DB_NAME = "corrections.sqlite3"
DDL = """
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE batches(
 revision INTEGER PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, actor TEXT NOT NULL,
 committed_at TEXT NOT NULL, input_hash TEXT NOT NULL, record_count INTEGER NOT NULL CHECK(record_count>0),
 previous_hash TEXT NOT NULL, batch_hash TEXT NOT NULL);
CREATE TABLE corrections(
 sequence INTEGER PRIMARY KEY, correction_id TEXT NOT NULL UNIQUE,
 revision INTEGER NOT NULL REFERENCES batches(revision), payload TEXT NOT NULL,
 payload_hash TEXT NOT NULL, previous_hash TEXT NOT NULL, entry_hash TEXT NOT NULL);
CREATE INDEX corrections_revision ON corrections(revision);
CREATE TRIGGER immutable_metadata_update BEFORE UPDATE ON metadata BEGIN SELECT RAISE(ABORT,'append-only store'); END;
CREATE TRIGGER immutable_metadata_delete BEFORE DELETE ON metadata BEGIN SELECT RAISE(ABORT,'append-only store'); END;
CREATE TRIGGER immutable_batches_update BEFORE UPDATE ON batches BEGIN SELECT RAISE(ABORT,'append-only store'); END;
CREATE TRIGGER immutable_batches_delete BEFORE DELETE ON batches BEGIN SELECT RAISE(ABORT,'append-only store'); END;
CREATE TRIGGER immutable_corrections_update BEFORE UPDATE ON corrections BEGIN SELECT RAISE(ABORT,'append-only store'); END;
CREATE TRIGGER immutable_corrections_delete BEFORE DELETE ON corrections BEGIN SELECT RAISE(ABORT,'append-only store'); END;
"""
TRIGGERS = {name: sql for sql, name in re.findall(r"^(CREATE TRIGGER (\w+) .*? END);$", DDL, re.M)}
NOTICE = ("Agent-recorded claim corrections, not source verification or operational acceptance. They mark "
          "indexed text as shaky or confirmed; they never change it. Authorized local use only.")

KINDS = ("correct", "dispute", "confirm", "retract")
# Kinds that open a correction on a claim; confirm and retract only resolve open ones.
OPENING = ("correct", "dispute")
# ``EXTERNAL`` sources are pinned references outside the corpus (a commit, a runtime snapshot, a collector
# receipt), kept in ``locator``. Adding them changes no stored field or the contract hash, so every existing
# store verifies unchanged; a reader that predates them refuses a record that cites one (fail closed).
EXTERNAL = ("code_commit", "cloud_runtime", "collector_receipt")
SOURCE_TYPES = ("document", "transcript", "question", *EXTERNAL)
RECORD_FIELDS = ("correction_id", "kind", "target", "statement", "summary", "source", "resolves",
                 "actor", "recorded_at")
TARGET_FIELDS = ("locator", "path", "line_start", "line_end", "source_hash", "receipt_id", "claim",
                 "claim_sha256")
SOURCE_FIELDS = ("type", "receipt_id", "locator", "question", "answer", "answered_by", "answered_on")
DRAFT_FIELDS = ("kind", "locator", "silver_id", "claim", "statement", "summary", "source", "resolves")
LIMITS = {"claim": 1000, "statement": 2000, "summary": 1000, "locator": 1000, "question": 1000,
          "answer": 2000, "answered_by": 200}
MAX_RECORDS = 100
ID = re.compile(r"cor-[a-f0-9]{20}")
RECEIPT = re.compile(r"D0*[1-9][0-9]*")
HASH = re.compile(r"[a-f0-9]{64}")
FILE_SCHEMA = "claim-corrections-v1"


def normalize(text):
    """Whitespace-collapsed text; claims match and hash in this form so reflowed lines still match."""
    return " ".join(text.split())


def claim_hash(claim):
    return hashlib.sha256(normalize(claim).encode("utf-8")).hexdigest()


def _text(value, name, nullable=False):
    if value is None and nullable:
        return
    require(isinstance(value, str) and value.strip() and "\0" not in value and len(value) <= LIMITS[name],
            f"{name} must be nonempty text of at most {LIMITS[name]} characters")


def check_source(source, kind, recorded=None):
    if source is None:
        require(kind == "retract", "A correct, dispute or confirm record must cite its source")
        return
    _exact(source, SOURCE_FIELDS, "source")
    require(source["type"] in SOURCE_TYPES, "source.type must be one of " + ", ".join(SOURCE_TYPES))
    if source["type"] == "question":
        for name in ("question", "answer", "answered_by"):
            _text(source[name], name)
        require(isinstance(source["answered_on"], str)
                and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", source["answered_on"]) is not None,
                "An answered question needs answered_on (YYYY-MM-DD)")
        try:
            answered = date.fromisoformat(source["answered_on"])
        except ValueError as error:
            raise contract.ReviewError("answered_on is not a calendar date") from error
        require(recorded is None or answered <= recorded.date(), "answered_on is after recording")
        require(source["receipt_id"] is None and source["locator"] is None,
                "An answered question cites no receipt or locator")
    elif source["type"] in EXTERNAL:
        from tools.review_events import contradictions  # the one definition of a pinned reference
        contradictions.check_source_ref(source["type"], source["locator"])
        require(source["receipt_id"] is None and all(
            source[name] is None for name in ("question", "answer", "answered_by", "answered_on")),
            "An external source cites only its pinned reference (locator); it has no receipt or question fields")
    else:
        require(isinstance(source["receipt_id"], str) and RECEIPT.fullmatch(source["receipt_id"]) is not None,
                "A document or transcript source needs its receipt_id (D…)")
        _text(source["locator"], "locator", nullable=True)
        require(all(source[name] is None for name in ("question", "answer", "answered_by", "answered_on")),
                "A document or transcript source has no question fields")


def check_target(target):
    """One stored target: where the quoted claim sat, its indexed source hash and the claim hash."""
    _exact(target, TARGET_FIELDS, "target")
    _text(target["locator"], "locator")
    contract.relative(target["path"])
    require(target["locator"] == target["path"] or target["locator"].startswith(target["path"] + "#"),
            "Target locator is not in its path")
    for name in ("line_start", "line_end"):
        require(target[name] is None or type(target[name]) is int and target[name] >= 0,
                "Target coordinates must be nonnegative integers")
    require((target["line_start"] is None) == (target["line_end"] is None)
            and (target["line_start"] is None or target["line_start"] <= target["line_end"]),
            "Invalid target coordinates")
    require(isinstance(target["source_hash"], str) and HASH.fullmatch(target["source_hash"]) is not None,
            "Target needs the indexed source hash")
    require(target["receipt_id"] is None or isinstance(target["receipt_id"], str)
            and RECEIPT.fullmatch(target["receipt_id"]) is not None, "Invalid target receipt_id")
    _text(target["claim"], "claim")
    require(target["claim_sha256"] == claim_hash(target["claim"]), "claim_sha256 does not hash the claim")


def check_record(record):
    """One stored record, on its own; ``replay`` checks it against the history."""
    _exact(record, RECORD_FIELDS, "Correction record")
    require(isinstance(record["correction_id"], str) and ID.fullmatch(record["correction_id"]) is not None,
            "Invalid correction_id")
    kind = record["kind"]
    require(kind in KINDS, "kind must be one of " + ", ".join(KINDS))
    target = record["target"]
    check_target(target)
    if kind == "correct":
        _text(record["statement"], "statement")
    else:
        require(record["statement"] is None, "Only a correct record carries a corrected statement")
    _text(record["summary"], "summary")
    validate_actor(record["actor"])
    recorded = contract.timestamp(record["recorded_at"])
    check_source(record["source"], kind, recorded)
    if record["source"] is not None and record["source"]["receipt_id"] is not None:
        require(record["source"]["receipt_id"] != target["receipt_id"],
                "A correction must cite a different document than the one it corrects")
    resolves = record["resolves"]
    require(isinstance(resolves, list) and len(set(resolves)) == len(resolves) <= MAX_RECORDS
            and all(isinstance(item, str) and ID.fullmatch(item) for item in resolves),
            "resolves must list distinct correction IDs")
    require(kind in OPENING or resolves, "A confirm or retract record must resolve an open correction")


def replay(records, resolved_by=None, by_id=None):
    """Validate ``records`` in order after an already validated history; returns the two indexes."""
    by_id = dict(by_id or {})
    resolved_by = dict(resolved_by or {})
    for record in records:
        check_record(record)
        require(record["correction_id"] not in by_id, "Duplicate correction ID")
        for target in record["resolves"]:
            prior = by_id.get(target)
            require(prior is not None, "resolves names an unknown correction: " + target)
            require(prior["kind"] in OPENING, "Only correct or dispute records can be resolved")
            require(target not in resolved_by, "Correction already resolved: " + target)
            require(prior["target"]["locator"] == record["target"]["locator"]
                    and prior["target"]["claim_sha256"] == record["target"]["claim_sha256"],
                    "A resolution must target the same claim as the correction it resolves")
            require(contract.timestamp(record["recorded_at"]) >= contract.timestamp(prior["recorded_at"]),
                    "A resolution cannot predate the correction it resolves")
            resolved_by[target] = record["correction_id"]
        by_id[record["correction_id"]] = record
    return by_id, resolved_by


class Snapshot:
    """One validated history: records in store order, and which correction resolved which."""

    def __init__(self, state, records, resolved_by):
        self.state, self.records, self.resolved_by = state, records, resolved_by
        self.by_id = {record["correction_id"]: record for record in records}

    def status(self, record):
        if record["kind"] not in OPENING:
            return "resolution"
        return "resolved" if record["correction_id"] in self.resolved_by else "open"

    def query(self, *, locator=None, path=None, status="all", limit=25, after=0):
        sqlite_store.check_page(limit, after)
        require(status in ("open", "resolved", "all"), "status must be open, resolved or all")
        matches = []
        for sequence, record in enumerate(self.records, 1):
            current = self.status(record)
            if (locator is not None and record["target"]["locator"] != locator
                    or path is not None and record["target"]["path"] != path
                    or status != "all" and current != status):
                continue
            matches.append({"sequence": sequence, "status": current,
                            "resolved_by": self.resolved_by.get(record["correction_id"]), "record": record})
        selected = [match for match in matches if match["sequence"] > after][:limit]
        remaining = sum(match["sequence"] > after for match in matches)
        return {"state": dict(self.state), "records": selected, "count": len(selected),
                "total_matching": len(matches),
                "next_after": selected[-1]["sequence"] if remaining > len(selected) else None}


# ---------------------------------------------------------------------------------------------- storage


def contract_hash():
    return fingerprint({"contract": CONTRACT, "ddl": DDL, "kinds": KINDS, "record": RECORD_FIELDS,
                        "target": TARGET_FIELDS, "source": SOURCE_FIELDS, "limits": LIMITS})


def inspect(connection):
    """``(state, records, resolved_by)`` after checking structure, both hash chains and every record."""
    metadata, revision, records, head_hash, batch_head_hash = STORE.inspect_chain(
        connection, triggers=TRIGGERS, table="corrections", noun="Correction", id_column="correction_id")
    _, resolved_by = replay(records)
    open_count = sum(r["kind"] in OPENING and r["correction_id"] not in resolved_by for r in records)
    state = STORE.build_state(metadata, revision, head_hash, batch_head_hash,
                              {"records": len(records), "open": open_count})
    return state, records, resolved_by


STORE = sqlite_store.SqliteStore(
    directory="corrections", db_name=DB_NAME, application_id=APPLICATION_ID, schema=SCHEMA, ddl=DDL,
    authority=AUTHORITY, label="Claim-correction", contract_hash=contract_hash, inspect=inspect,
    snapshot_cls=Snapshot, module_name=__name__)
locations, schema_sql, initialize = STORE.locations, STORE.schema_sql, STORE.initialize
snapshot, verified_snapshot, backup = STORE.snapshot, STORE.verified_snapshot, STORE.backup
backup_inventory, prune, restore = STORE.backup_inventory, STORE.prune, STORE.restore
read, status = STORE.read, STORE.status
_registered, _exact, _locate = sqlite_store.registered, sqlite_store.exact, sqlite_store.locate_target


def draft(value):
    """A submitted correction in canonical form (every field present, missing ones null/empty)."""
    require(isinstance(value, dict) and set(value) <= set(DRAFT_FIELDS) and "kind" in value,
            "A correction names its kind and only: " + ", ".join(DRAFT_FIELDS))
    result = {name: value.get(name) for name in DRAFT_FIELDS}
    result["resolves"] = list(value.get("resolves") or [])
    source = value.get("source")
    if isinstance(source, dict):
        require(set(source) <= set(SOURCE_FIELDS), "source may contain only: " + ", ".join(SOURCE_FIELDS))
        result["source"] = {name: source.get(name) for name in SOURCE_FIELDS}
    require(result["kind"] in KINDS, "kind must be one of " + ", ".join(KINDS))
    if result["kind"] in OPENING:
        require((result["locator"] is not None or result["silver_id"] is not None) and result["claim"] is not None,
                "A correct or dispute record names the locator (or a silver_id) and quotes the claim")
    else:
        require(result["locator"] is None and result["silver_id"] is None and result["claim"] is None,
                "A confirm or retract record takes its target from the correction it resolves")
    return result


def corrections_file(value):
    """Drafts from a corrections file that accompanies a newer document or meeting transcript."""
    require(isinstance(value, dict) and set(value) <= {"schema", "source", "corrections"}
            and value.get("schema") == FILE_SCHEMA, f"Corrections file needs schema {FILE_SCHEMA}")
    items = value.get("corrections")
    require(isinstance(items, list) and 1 <= len(items) <= MAX_RECORDS,
            f"Corrections file lists 1 to {MAX_RECORDS} corrections")
    shared = value.get("source")
    return [draft({**item, "source": item.get("source", shared)} if isinstance(item, dict) else item)
            for item in items]


def _records(root, drafts, actor, ids, known):
    """Stored records for ``drafts``: new claims are located in the fresh index, resolutions copy
    the target of the correction they resolve."""
    built, by_id = [], dict(known)
    recorded_at = store.now()
    for value, correction_id in zip(drafts, ids):
        if value["kind"] in OPENING:
            locator = sqlite_store.silver_locator(root, value)
            _text(value["claim"], "claim")
            _text(locator, "locator")
            target = _locate(root, locator, value["claim"])
        else:
            prior = by_id.get(value["resolves"][0]) if value["resolves"] else None
            require(prior is not None, "resolves names an unknown correction")
            target = prior["target"]
        source = value["source"]
        if source is not None and source.get("receipt_id") is not None:
            _registered(root, source["receipt_id"])
        record = {"correction_id": correction_id, "kind": value["kind"], "target": target,
                  "statement": value["statement"], "summary": value["summary"], "source": source,
                  "resolves": value["resolves"], "actor": actor, "recorded_at": recorded_at}
        built.append(record)
        by_id[correction_id] = record
    return built


def append(root, drafts, actor, request_id, expected_state):
    """Record ``drafts`` (see ``draft``) in one transaction; all or none."""
    def plan(inspected, drafts, stems):
        _, existing, resolved_by = inspected
        known = {record["correction_id"]: record for record in existing}
        incoming = _records(root, drafts, actor, ["cor-" + stem for stem in stems], known)
        replay(incoming, resolved_by, known)
        return incoming, None, None

    return STORE.append(root, drafts, actor, request_id, expected_state, plan=plan,
                        id_of=lambda r: r["correction_id"], max_records=MAX_RECORDS, item_noun="corrections",
                        normalize_draft=draft, state_required=True, count_key="records",
                        table="corrections", id_column="correction_id", ids_key="correction_ids")


# ---------------------------------------------------------------------------------------------- command line

def _source(args):
    if args.source_type is None:
        require(not any((args.source_receipt, args.source_locator, args.question, args.answer,
                         args.answered_by, args.answered_on)), "Source details need --source-type")
        return None
    return {"type": args.source_type, "receipt_id": args.source_receipt, "locator": args.source_locator,
            "question": args.question, "answer": args.answer, "answered_by": args.answered_by,
            "answered_on": args.answered_on}


def _mutate(args):
    if args.command == "intake":
        drafts = corrections_file(contract.read_json(args.input)[0])
    elif args.command == "record":
        drafts = [{"kind": args.kind, "locator": args.locator, "silver_id": args.silver_id, "claim": args.claim,
                   "statement": args.statement, "summary": args.summary, "source": _source(args)}]
    else:
        drafts = [{"kind": args.kind, "summary": args.summary, "source": _source(args),
                   "resolves": args.correction_ids}]
    return append(args.root, drafts, args.actor, args.request_id, args.expected_state)


def main(argv=None):
    parser, sub = sqlite_store.common_parser(__doc__)
    listing = sub.add_parser("list", allow_abbrev=False, help="List recorded corrections")
    listing.add_argument("--locator")
    listing.add_argument("--path")
    listing.add_argument("--status", choices=("open", "resolved", "all"), default="all")
    sqlite_store.add_paging(listing, 25)
    writes = []
    record = sub.add_parser("record", allow_abbrev=False, help="Correct or dispute a quoted claim at a locator")
    record.add_argument("--kind", choices=OPENING, required=True)
    record.add_argument("--locator", help="Indexed locator of the claim (or name --silver-id)")
    record.add_argument("--silver-id", help="A live Silver node or edge ID; targets the line it cites")
    record.add_argument("--claim", required=True, help="Exact claim text quoted from the indexed section")
    record.add_argument("--statement", help="The corrected statement (correct only)")
    writes.append(record)
    resolve = sub.add_parser("resolve", allow_abbrev=False, help="Confirm or retract open corrections")
    resolve.add_argument("correction_ids", nargs="+")
    resolve.add_argument("--kind", choices=("confirm", "retract"), required=True)
    writes.append(resolve)
    for command in writes:
        command.add_argument("--summary", required=True, help="What is wrong, disputed or settled, and why")
        command.add_argument("--source-type", choices=SOURCE_TYPES)
        command.add_argument("--source-receipt", help="Receipt of the newer document or transcript")
        command.add_argument("--source-locator", help="Where in that document or transcript")
        command.add_argument("--question")
        command.add_argument("--answer")
        command.add_argument("--answered-by")
        command.add_argument("--answered-on", help="YYYY-MM-DD")
    intake = sub.add_parser("intake", allow_abbrev=False,
                            help=f"Record a {FILE_SCHEMA} JSON file in one transaction")
    intake.add_argument("input", type=Path)
    writes.append(intake)
    sqlite_store.add_write_options(writes, expected_state="required")
    sqlite_store.add_backup_commands(sub)
    args = parser.parse_args(argv)
    return sqlite_store.run_cli(
        sys.modules[__name__], args, program="corrections", notice=NOTICE, min_receipt_chars=60000,
        mutations=("record", "resolve", "intake"),
        query_fn=lambda current, a: current.query(locator=a.locator, path=a.path, status=a.status,
                                                  limit=a.limit, after=a.after),
        mutate_fn=_mutate)


if __name__ == "__main__":
    sys.exit(main())
