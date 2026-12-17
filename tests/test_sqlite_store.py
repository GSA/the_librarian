"""The shared review-store base keeps each store's on-disk format, module surface and snapshot receipt."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from tools.catalog import catalog_store as catalog
from tools.review_events import (
    cards, contradictions, corrections, event_store as events, learnings, sqlite_store, validity,
)
from tools.review_events.review_events import ReviewError

# SHA-256 of ``schema_sql()`` as written before the stores shared one base (Kata kth2).
SCHEMA_HASHES = {
    "corrections": "884795aee1be86c2f43adaaafaafe6747f2663558cb0e87b2fcd35dd4da7037c",
    "learnings": "b6fe1b2388721756c1dcd09a54cb6152ea62a8aa49c9b871d19a141cc097d6d9",
    "contradictions": "63f7c678b00ee0cc092af9d2ad6f582d36f9314984889e70cee09c3ee832a03f",
    "cards": "f94a9b7df94865c68c06075224a7d8a1108789d9dd72e0ca46ae27866dc50f26",
    "validity": "d8a2323fa414acf7523ed4b79c4910015c132df6f60a710073d640b5e52b5152",
}
NAMES = ("locations", "schema_sql", "initialize", "snapshot", "verified_snapshot", "backup",
         "backup_inventory", "prune", "restore", "read", "status", "_registered", "_exact")
MODULES = {"corrections": corrections, "learnings": learnings, "contradictions": contradictions,
           "cards": cards, "validity": validity}


class SharedBaseTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        catalog.initialize(self.root)
        events.initialize(self.root)

    def test_every_module_keeps_its_public_storage_names(self):
        for name, module in MODULES.items():
            for attribute in NAMES:
                self.assertTrue(callable(getattr(module, attribute)), f"{name}.{attribute}")
            self.assertIsInstance(module.STORE, sqlite_store.SqliteStore)

    def test_schema_sql_is_pragmas_then_the_module_ddl(self):
        for name, module in MODULES.items():
            expected = (f"PRAGMA application_id={module.APPLICATION_ID};\n"
                        f"PRAGMA user_version={module.SCHEMA};\n{module.DDL}")
            self.assertEqual(module.schema_sql(), expected, name)
            digest = hashlib.sha256(expected.encode()).hexdigest()
            self.assertEqual(SCHEMA_HASHES[name], digest, name)

    def test_each_store_has_its_own_directory_and_database_name(self):
        for name, module in MODULES.items():
            home, db, backups = module.locations(self.root)
            self.assertEqual((home.name, db.name, backups.name), (name, f"{name}.sqlite3", "backups"))

    def test_init_snapshot_receipt_and_restore_round_trip(self):
        for name, module in MODULES.items():
            result = module.initialize(self.root)
            self.assertEqual(result["authority"], module.AUTHORITY, name)
            with self.assertRaises(ReviewError):
                module.initialize(self.root)
            home, db, backups = module.locations(self.root)
            with closing(sqlite3.connect(db)) as connection:
                self.assertEqual(connection.execute("PRAGMA application_id").fetchone()[0], module.APPLICATION_ID)
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], module.SCHEMA)
            taken = module.backup(self.root)
            receipt = json.loads(Path(taken["receipt"]).read_text())
            self.assertEqual(set(receipt), {"backup_version", "created_at", "reason", "database", "sha256",
                                            "bytes", "state"}, name)
            self.assertEqual(receipt["reason"], "manual")
            self.assertEqual(module.verified_snapshot(taken["snapshot"]), receipt["state"])
            self.assertTrue(module.backup_inventory(self.root), name)
            restored = module.restore(self.root, taken["snapshot"], result["state_token"])
            self.assertEqual(restored["store_id"], result["store_id"])
            self.assertIsNotNone(restored["safety_backup"])

    def test_missing_store_refusal_names_the_store(self):
        for module, label in ((corrections, "Claim-correction"), (learnings, "Agent-learning"),
                              (contradictions, "Agent-contradiction"), (cards, "Answer-card"),
                              (validity, "Document-validity")):
            with self.assertRaisesRegex(ReviewError, label + " store is missing"):
                module.prune(self.root)


if __name__ == "__main__":
    unittest.main()
