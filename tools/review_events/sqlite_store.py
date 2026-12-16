"""The storage code the append-only review-event authority stores share (corrections, learnings,
contradictions): paths, empty-store creation, verified snapshots, backup, prune and restore.

Each store module keeps its own contract, DDL, hash chain checks (``inspect``), replay and append, and
builds one ``SqliteStore`` from them; the module-level ``locations``, ``initialize``, ``snapshot``,
``verified_snapshot``, ``backup``, ``backup_inventory``, ``prune`` and ``restore`` are that object's
methods. Nothing here changes the on-disk format or the snapshot receipt.
"""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import uuid

from tools import backups as snapshots, durable
from tools.durable import fsync_directory
from tools.review_events import event_store as store, review_events as contract
from tools.review_events.event_history import canonical, require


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


class SqliteStore:
    """One authority store beside the review-event store. ``inspect(connection)`` returns a tuple
    whose first item is the state (with ``store_id``, ``revision`` and ``state_token``); ``contract_hash()``
    is the contract the store pins in its metadata; ``label`` names the store in refusals."""

    def __init__(self, *, directory, db_name, application_id, schema, ddl, authority, label,
                 contract_hash, inspect):
        self.directory, self.db_name, self.application_id, self.schema = directory, db_name, application_id, schema
        self.ddl, self.authority, self.label = ddl, authority, label
        self.contract_hash, self.inspect = contract_hash, inspect

    def locations(self, root, *, allow_missing=False):
        review_home = store.locations(root, allow_missing=allow_missing)[0]
        home = contract.safe_path(review_home / self.directory)
        return home, home / self.db_name, home / "backups"

    def schema_sql(self):
        return f"PRAGMA application_id={self.application_id};\nPRAGMA user_version={self.schema};\n{self.ddl}"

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
