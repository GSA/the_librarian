"""The storage, hash-chain verification, batch-commit and CLI plumbing shared by the five append-only
review-event authority stores (corrections, learnings, contradictions, cards, validity).

Each store module keeps its own contract, DDL, record checks, replay and domain commands, and builds one
``SqliteStore`` from them; the module-level ``locations``, ``schema_sql``, ``initialize``, ``snapshot``,
``verified_snapshot``, ``backup``, ``backup_inventory``, ``prune``, ``restore``, ``read`` and ``status``
are that object's methods. Nothing here changes the on-disk format or the snapshot receipt.
"""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import hashlib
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

STATE_TOKEN = re.compile(r"[a-f0-9]{64}")


def registered(root, receipt_id):
    """Refuse a receipt the catalog does not know."""
    from tools.catalog import catalog_store as catalog
    try:
        catalog.receipt_metadata(root, [receipt_id])
    except catalog.CatalogError as error:
        raise contract.ReviewError(f"Cited receipt {receipt_id} is not in the catalog: {error}") from error


def exact(value, fields, name):
    require(isinstance(value, dict) and set(value) == set(fields),
            f"{name} must contain exactly: {', '.join(fields)}")


def locate_target(root, locator, claim):
    """Locate ``claim`` at ``locator`` in the fresh index, wrapping index errors as ``ReviewError``."""
    from tools.context_index import corrections as reading
    from tools.context_index.context_index import IndexError_
    try:
        return reading.target(root, locator, claim)
    except (IndexError_, OSError, sqlite3.Error) as error:
        raise contract.ReviewError(str(error)) from error


def silver_locator(root, draft):
    """The locator a draft targets: its own, or the line a live Silver node or edge (``silver_id``) cites in the
    published projection. Naming both requires them to agree; the quoted claim is then checked at that line like
    any other, and the stored target is the indexed locator (a Silver ID is not stored)."""
    silver_id, locator = draft.get("silver_id"), draft.get("locator")
    if silver_id is None:
        return locator
    from tools.context_index import silver
    from tools.context_index.context_index import IndexError_
    require(isinstance(silver_id, str) and 0 < len(silver_id) <= 200, "silver_id must be a Silver node or edge ID")
    try:
        cited = silver.target_locator(root, silver_id)
    except (IndexError_, OSError, sqlite3.Error) as error:
        raise contract.ReviewError(str(error)) from error
    require(locator in (None, cited), f"The locator is not cited by Silver ID {silver_id}; name only the silver_id")
    return cited


def json_option(text, option_name):
    try:
        return json.loads(text, object_pairs_hook=contract.pairs)
    except ValueError as error:
        raise contract.ReviewError(f"{option_name} must be a JSON object: {error}") from error


def check_page(limit, after):
    """The shared bounds of a paged ``query``: ``limit`` 1-100 and a nonnegative ``after`` sequence."""
    require(type(limit) is int and 1 <= limit <= 100, "limit must be an integer from 1 to 100")
    require(type(after) is int and after >= 0, "after must be a nonnegative sequence")


def page(matches, sequence_of, after, limit):
    """``(selected, next_after)``: up to ``limit`` of ``matches`` past ``after``, and the cursor for more."""
    later = [match for match in matches if sequence_of(match) > after]
    selected = later[:limit]
    return selected, sequence_of(selected[-1]) if len(later) > len(selected) else None


def common_parser(description):
    """Build an authority-store CLI parser with ``--root``, ``--max-chars``, ``init``, ``status`` and ``backup``."""
    parser = argparse.ArgumentParser(description=description, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=contract.ROOT)
    parser.add_argument("--max-chars", type=int, default=60000)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "status", "backup"):
        sub.add_parser(name, allow_abbrev=False)
    return parser, sub


def add_write_options(commands, *, expected_state=None):
    """Add ``--actor`` and ``--request-id`` to each write command, then ``--expected-state`` when
    ``expected_state`` is ``"required"`` or ``"optional"``."""
    for command in commands:
        command.add_argument("--actor", required=True)
        command.add_argument("--request-id", required=True)
    for command in commands if expected_state else ():
        if expected_state == "required":
            command.add_argument("--expected-state", required=True)
        else:
            command.add_argument("--expected-state", help="Refuse unless the store is at this state token")


def add_paging(listing, default_limit):
    listing.add_argument("--limit", type=int, default=default_limit)
    listing.add_argument("--after", type=int, default=0)


def write_receipt(result, *names):
    """The bounded write receipt: identifiers and state, never the submitted text."""
    keep = ("command", "idempotent", "store_id", "revision", *names, "state_token", "committed_revision")
    return {name: result[name] for name in keep if name in result}


def add_backup_commands(sub):
    restore_command = sub.add_parser("restore", allow_abbrev=False)
    restore_command.add_argument("snapshot", type=Path)
    restore_command.add_argument("--expected-state")
    verify = sub.add_parser("verify-backup", allow_abbrev=False)
    verify.add_argument("snapshot", type=Path)


def run_cli(module, args, *, program, notice, min_receipt_chars, mutations, query_fn, mutate_fn):
    """Dispatch common store subcommands, delegate ``list`` and mutations, and enforce the output budget."""
    try:
        require(1 <= args.max_chars <= 1000000, "Output budget must be 1-1000000 characters")
        if args.command in ("init", *mutations, "backup", "restore"):
            require(args.max_chars >= min_receipt_chars,
                    f"Mutations require a receipt budget of at least {min_receipt_chars}")
        if args.command == "init":
            result = module.initialize(args.root)
        elif args.command == "status":
            result = module.status(args.root)
        elif args.command == "list":
            current = module.read(args.root)
            require(current is not None, f"{module.STORE.label} store is missing; run init first")
            result = {"command": "list", **query_fn(current, args)}
        elif args.command == "backup":
            result = module.backup(args.root)
        elif args.command == "verify-backup":
            result = {"command": "verify-backup", **module.verified_snapshot(args.snapshot)}
        elif args.command == "restore":
            result = module.restore(args.root, args.snapshot, args.expected_state)
        else:
            result = mutate_fn(args)
        output = canonical({"notice": notice, **result}) + "\n"
        require(len(output) <= args.max_chars, "Complete output exceeds budget; no fields were truncated")
        sys.stdout.write(output)
        return 0
    except (contract.ReviewError, OSError, sqlite3.Error, ValueError, KeyError, TypeError, RecursionError) as error:
        message = str(error) if isinstance(error, (contract.ReviewError, ValueError)) else type(error).__name__
        print(f"{program}: {message}", file=sys.stderr)
        return 1


class SqliteStore:
    """One authority store beside the review-event store. ``inspect(connection)`` returns a tuple
    whose first item is the state (with ``store_id``, ``revision`` and ``state_token``); ``contract_hash()``
    is the contract the store pins in its metadata; ``label`` names the store in refusals."""

    def __init__(self, *, directory, db_name, application_id, schema, ddl, authority, label,
                 contract_hash, inspect, snapshot_cls=None, module_name=None):
        self.directory, self.db_name, self.application_id, self.schema = directory, db_name, application_id, schema
        self.ddl, self.authority, self.label = ddl, authority, label
        self.contract_hash, self.inspect = contract_hash, inspect
        self.snapshot_cls, self.module_name = snapshot_cls, module_name

    def _module_attr(self, name, fallback):
        module = sys.modules.get(self.module_name) if self.module_name else None
        return getattr(module, name, fallback) if module is not None else fallback

    def locations(self, root, *, allow_missing=False):
        review_home = store.locations(root, allow_missing=allow_missing)[0]
        home = contract.safe_path(review_home / self.directory)
        return home, home / self.db_name, home / "backups"

    def schema_sql(self):
        return f"PRAGMA application_id={self.application_id};\nPRAGMA user_version={self.schema};\n{self.ddl}"

    def read(self, root):
        _, db, _ = self._module_attr("locations", self.locations)(root)
        if not db.exists():
            return None
        try:
            with closing(store.connect(db)) as connection:
                connection.execute("BEGIN")
                return self.snapshot_cls(*self.inspect(connection))
        except contract.ReviewError:
            raise
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RecursionError) as error:
            raise contract.ReviewError(
                f"Cannot read validated {self.label.lower()} store: {type(error).__name__}") from error

    def status(self, root):
        current = self._module_attr("read", self.read)(root)
        require(current is not None, f"{self.label} store is missing; run init first")
        return {"command": "status", **current.state}

    def _verify_header(self, connection, triggers):
        article = "an" if self.label[0].lower() in "aeiou" else "a"
        require(connection.execute("PRAGMA application_id").fetchone()[0] == self.application_id,
                f"Not {article} {self.label.lower()} store")
        require(connection.execute("PRAGMA user_version").fetchone()[0] == self.schema, "Unsupported store version")
        require([r[0] for r in connection.execute("PRAGMA integrity_check")] == ["ok"], "SQLite integrity check failed")
        require(not list(connection.execute("PRAGMA foreign_key_check")), "Foreign-key integrity check failed")
        metadata = dict(connection.execute("SELECT key,value FROM metadata"))
        require(set(metadata) == {"store_id", "created_at", "contract_hash", "authority"}, "Invalid store metadata")
        require(metadata["authority"] == self.authority and metadata["contract_hash"] == self.contract_hash(),
                "Stored contract differs from installed contract; explicit migration required")
        require(str(uuid.UUID(metadata["store_id"])) == metadata["store_id"], "Invalid store identity")
        contract.timestamp(metadata["created_at"])
        for name, sql in triggers.items():
            row = connection.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
            require(row is not None and row[0] == sql, "Append-only trigger missing or changed")
        return metadata

    @staticmethod
    def _verify_records(connection, *, table, noun, id_column, id_of, check_record, max_entries):
        rows = [dict(r) for r in connection.execute(f"SELECT * FROM {table} ORDER BY sequence")]
        previous, records, members = "", [], {}
        lower_noun = noun.lower()
        for sequence, row in enumerate(rows, 1):
            require(row["sequence"] == sequence and row["previous_hash"] == previous,
                    f"Broken {lower_noun} hash chain")
            record = json.loads(row["payload"], object_pairs_hook=contract.pairs)
            require(isinstance(record, dict) and row["payload"] == canonical(record)
                    and row["payload_hash"] == fingerprint(record), f"{noun} payload hash mismatch")
            if check_record is not None:
                check_record(record)
                require(row[id_column] == id_of(record), f"{noun} ID mismatch")
            else:
                require(row[id_column] == record.get(id_column), f"{noun} payload hash mismatch")
            require(row["entry_hash"] == fingerprint({k: v for k, v in row.items() if k != "entry_hash"}),
                    f"{noun} chain integrity mismatch")
            previous = row["entry_hash"]
            records.append(record)
            members.setdefault(row["revision"], []).append(record)
        if max_entries is not None:
            require(len(records) <= max_entries, "Store exceeds its entry bound")
        return records, members, previous

    @staticmethod
    def _verify_batches(connection, members, *, noun, check_batch=None):
        batches = [dict(r) for r in connection.execute("SELECT * FROM batches ORDER BY revision")]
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
            if check_batch is not None:
                check_batch(batch, recorded)
            require(all(record["actor"] == batch["actor"] for record in recorded),
                    f"{noun} actor differs from batch attribution")
            previous_batch = batch["batch_hash"]
        require(set(members) <= set(range(1, len(batches) + 1)), f"{noun} references an invalid batch")
        return len(batches), previous_batch

    def inspect_chain(self, connection, *, triggers, table="entries", noun="Entry", id_column="entry_id",
                      id_of=None, check_record=None, max_entries=None, check_batch=None):
        metadata = self._verify_header(connection, triggers)
        records, members, head_hash = self._verify_records(
            connection, table=table, noun=noun, id_column=id_column, id_of=id_of,
            check_record=check_record, max_entries=max_entries)
        revision, batch_head_hash = self._verify_batches(connection, members, noun=noun, check_batch=check_batch)
        return metadata, revision, records, head_hash, batch_head_hash

    def build_state(self, metadata, revision, head_hash, batch_head_hash, counts):
        state = {"store_id": metadata["store_id"], "revision": revision, **counts, "head_hash": head_hash,
                 "batch_head_hash": batch_head_hash, "authority": self.authority,
                 "contract_hash": metadata["contract_hash"]}
        state["state_token"] = fingerprint(state)
        return state

    def prepare_append(self, root, drafts, actor, request_id, expected_state, *,
                       max_records, item_noun, normalize_draft, state_required=False):
        validate_actor(actor)
        validate_request(request_id)
        require(isinstance(drafts, list) and 1 <= len(drafts) <= max_records,
                f"A request records 1 to {max_records} {item_noun}")
        normalized = [normalize_draft(value) for value in drafts]
        valid_token = isinstance(expected_state, str) and STATE_TOKEN.fullmatch(expected_state) is not None
        require(valid_token if state_required else (expected_state is None or valid_token),
                "expected_state must be a state token")
        home, db, backups = self._module_attr("locations", self.locations)(root)
        require(db.exists(), f"{self.label} store is missing; run init first")
        return normalized, fingerprint(normalized), home, db, backups

    @staticmethod
    def idempotent_append(connection, state, *, actor, request_id, input_hash,
                          table="entries", id_column="entry_id", ids_key="entry_ids", extra_fn=None):
        prior = connection.execute("SELECT * FROM batches WHERE request_id=?", (request_id,)).fetchone()
        if prior is None:
            return None
        require(prior["actor"] == actor and prior["input_hash"] == input_hash,
                "Request ID reused with a different actor or payload")
        ids = [row[0] for row in connection.execute(
            f"SELECT {id_column} FROM {table} WHERE revision=? ORDER BY sequence", (prior["revision"],))]
        extra = extra_fn(prior) if extra_fn is not None else {}
        return {"command": "append", "idempotent": True, **state, "committed_revision": prior["revision"],
                ids_key: ids, **extra, "backup": None, "retention": None}

    def append(self, root, drafts, actor, request_id, expected_state, *, plan, id_of, max_records, item_noun,
               normalize_draft, max_entries=None, state_required=False, count_key="entries",
               table="entries", id_column="entry_id", ids_key="entry_ids", extra_fn=None):
        """Record ``drafts`` in one locked transaction; all or none, idempotent per ``request_id``.

        ``plan(inspected, drafts, digests)`` returns ``(records, extra_batch, extra_result)``: the records
        to store, extra batch columns and extra receipt fields. ``inspected`` is the store's ``inspect``
        result (state first, then its history) and ``digests`` the 20-hex identifier stem per draft."""
        drafts, input_hash, home, db, backups = self.prepare_append(
            root, drafts, actor, request_id, expected_state,
            max_records=max_records, item_noun=item_noun, normalize_draft=normalize_draft,
            state_required=state_required)
        with store.writer_lock(home), closing(store.connect(db, write=True)) as connection:
            inspected = self.inspect(connection)
            state = inspected[0]
            prior = self.idempotent_append(
                connection, state, actor=actor, request_id=request_id, input_hash=input_hash,
                table=table, id_column=id_column, ids_key=ids_key, extra_fn=extra_fn)
            if prior is not None:
                return prior
            require(expected_state is None or state["state_token"] == expected_state,
                    "Stale state token; re-read status before writing")
            if max_entries is not None:
                require(state["entries"] + len(drafts) <= max_entries,
                        f"The store is full ({max_entries} entries); an operator must back it up and plan a successor")
            digests = [self.identifier_stem(state["store_id"], request_id, number) for number in range(len(drafts))]
            records, extra_batch, extra_result = plan(inspected, drafts, digests)
            return self.commit_batch(
                root, connection, db, backups, state, records, actor=actor, request_id=request_id,
                input_hash=input_hash, start_sequence=state[count_key], id_of=id_of, table=table,
                id_column=id_column, ids_key=ids_key, extra_batch=extra_batch, extra_result=extra_result)

    @staticmethod
    def identifier_stem(store_id, request_id, number):
        """The 20-hex stem of a record ID: stable per store, request and position, so a retry reuses it."""
        return hashlib.sha256(f"{store_id}:{request_id}:{number}".encode()).hexdigest()[:20]

    def commit_batch(self, root, connection, db, backups, state, records, *,
                     actor, request_id, input_hash, start_sequence, id_of,
                     table="entries", id_column="entry_id", ids_key="entry_ids",
                     extra_batch=None, extra_result=None):
        taken, retention = snapshots.daily_snapshot(
            backups, store_id=state["store_id"], take=lambda: self.snapshot(connection, backups, "daily"),
            verify=self.verified_snapshot, errors=(contract.ReviewError,),
            days=contract.policy.backup_retention_days(root))
        committed = False
        try:
            connection.execute("BEGIN IMMEDIATE")
            require(connection.execute("SELECT count(*) FROM batches").fetchone()[0] == state["revision"],
                    "Store changed outside the writer lock")
            revision = state["revision"] + 1
            batch = {"revision": revision, "request_id": request_id, "actor": actor,
                     "committed_at": store.now(), "input_hash": input_hash, "record_count": len(records),
                     **(extra_batch or {}), "previous_hash": state["batch_head_hash"]}
            batch["batch_hash"] = fingerprint(batch)
            placeholders = ",".join("?" * len(batch))
            connection.execute(f"INSERT INTO batches VALUES ({placeholders})", tuple(batch.values()))
            previous = state["head_hash"]
            for sequence, record in enumerate(records, start_sequence + 1):
                row = {"sequence": sequence, id_column: id_of(record), "revision": revision,
                       "payload": canonical(record), "payload_hash": fingerprint(record), "previous_hash": previous}
                row["entry_hash"] = fingerprint(row)
                connection.execute(f"INSERT INTO {table} VALUES (?,?,?,?,?,?,?)", tuple(row.values()))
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
        updated = self.inspect(connection)[0]
        return {"command": "append", "idempotent": False, **updated, ids_key: [id_of(r) for r in records],
                **(extra_result or {}), "backup": taken, "retention": retention}

    def initialize(self, root):
        home, db, backups = self.locations(root)
        with store.writer_lock(home):
            require(not db.exists(), "Store already exists; init never overwrites history")
            temporary = home / ("init-" + uuid.uuid4().hex + ".partial")
            store.reserve(temporary)
            try:
                with closing(sqlite3.connect(temporary, isolation_level=None)) as connection:
                    connection.execute("PRAGMA journal_mode=DELETE")
                    connection.execute("PRAGMA synchronous=FULL")
                    connection.executescript(self.schema_sql())
                    metadata = {"store_id": str(uuid.uuid4()), "created_at": store.now(),
                                "contract_hash": self.contract_hash(), "authority": self.authority}
                    connection.executemany("INSERT INTO metadata VALUES (?,?)", metadata.items())
                    connection.row_factory = sqlite3.Row
                    state = self.inspect(connection)[0]
                    initial = self.snapshot(connection, backups, "init")
                store.seal(temporary)
                os.replace(temporary, db)
                fsync_directory(home)
                return {"command": "init", **state, "backup": initial}
            finally:
                if temporary.exists():
                    temporary.unlink()

    def snapshot(self, connection, backups, reason):
        state = self.inspect(connection)[0]
        store.private_directory(backups)
        name = f"{state['store_id']}-r{state['revision']:08d}-{reason}-{uuid.uuid4().hex}"
        final, temporary, receipt = (backups / (name + suffix) for suffix in (".sqlite3", ".partial", ".json"))
        store.reserve(temporary)
        try:
            with closing(sqlite3.connect(temporary)) as target:
                connection.backup(target)
            with closing(store.connect(temporary)) as target:
                require(self.inspect(target)[0] == state, "Backup does not match committed store")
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

    def verified_snapshot(self, path):
        path = store.private_file(path)
        require(path.suffix == ".sqlite3", "Snapshot must be a SQLite file")
        record, _ = contract.read_json(store.private_file(path.with_suffix(".json")))
        require(isinstance(record, dict) and set(record) == snapshots.RECEIPT_FIELDS
                and record["backup_version"] == 1 and record["database"] == path.name, "Invalid backup receipt")
        contract.timestamp(record["created_at"])
        require(path.stat().st_size == record["bytes"] and store.file_hash(path) == record["sha256"],
                "Snapshot bytes differ from backup receipt")
        with closing(store.connect(path)) as connection:
            require(self.inspect(connection)[0] == record["state"], "Snapshot state differs from receipt")
        return record["state"]

    def backup(self, root):
        home, db, backups = self.locations(root)
        with store.writer_lock(home), closing(store.connect(db)) as connection:
            return {"command": "backup", **self.snapshot(connection, backups, "manual")}

    def backup_inventory(self, root):
        return snapshots.inventory(self.locations(root)[2])

    def prune(self, root, *, apply=False):
        """Operator prune: newest verified snapshot per UTC day inside the window; dry run by default."""
        home, db, backups = self.locations(root)
        require(db.exists(), f"{self.label} store is missing; run init first")
        # Hold the writer lock so prune cannot overlap a write's retention or a restore.
        with store.writer_lock(home), closing(store.connect(db)) as connection:
            store_id = self.inspect(connection)[0]["store_id"]
            return snapshots.prune(backups, store_id=store_id, verify=self.verified_snapshot,
                                   errors=(contract.ReviewError,),
                                   days=contract.policy.backup_retention_days(root), apply=apply, thin=True)

    def restore(self, root, source, expected_state=None):
        """Replace the store with a verified snapshot of the same lineage (a pre-restore backup is kept)."""
        source = store.private_file(source)
        source_state = self.verified_snapshot(source)
        home, db, backups = self.locations(root)
        require(source != db, "Restore source cannot be the live store")
        with store.writer_lock(home):
            safety = None
            if db.exists():
                with closing(store.connect(db)) as connection:
                    state = self.inspect(connection)[0]
                    require(expected_state == state["state_token"],
                            "Replacing a store requires its current --expected-state")
                    require(source_state["store_id"] == state["store_id"], "Cannot replace a different store lineage")
                    safety = self.snapshot(connection, backups, "pre-restore")
            else:
                require(expected_state is None, "Absent store must not have replacement expectations")
            temporary = home / ("restore-" + uuid.uuid4().hex + ".partial")
            store.reserve(temporary)
            try:
                with closing(store.connect(source)) as original, closing(sqlite3.connect(temporary)) as target:
                    original.backup(target)
                with closing(store.connect(temporary)) as restored:
                    require(self.inspect(restored)[0] == source_state, "Restored state differs from snapshot")
                store.seal(temporary)
                for suffix in ("-wal", "-shm", "-journal"):
                    require(not Path(str(db) + suffix).exists(), "SQLite sidecar present; stop and recover explicitly")
                os.replace(temporary, db)
                fsync_directory(home)
                return {"command": "restore", **source_state, "safety_backup": safety}
            finally:
                if temporary.exists():
                    temporary.unlink()
