"""The authority-store descriptor table (Kata dv2n): one row per store, read by every consumer."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import store_audit, stores
from tools.catalog import catalog_store as catalog
from tools.intake import store as ledger
from tools.review_events import corrections, event_store as events

ROOT = Path(__file__).resolve().parents[1]


class DescriptorTableTests(unittest.TestCase):
    def test_every_row_names_a_complete_store_with_its_own_schema_snapshot(self):
        self.assertEqual(len(set(stores.NAMES)), len(stores.NAMES))
        for store in stores.AUTHORITY:
            module = store.load()
            for function in ("locations", "status", "backup", "backup_inventory", "prune", store.verifier):
                self.assertTrue(callable(getattr(module, function)), (store.name, function))
            snapshot = (ROOT / "tools/schemas" / store.schema_file).read_text()
            self.assertIn(f"PRAGMA application_id={store.application_id()};", snapshot, store.name)

    def test_only_the_catalog_review_events_learnings_cards_and_contradictions_are_created_by_default(self):
        self.assertEqual({s.name for s in stores.AUTHORITY if s.init_by_default},
                         {"catalog", "review-events", "agent-learnings", "answer-cards", "agent-contradictions"})
        self.assertEqual({s.name for s in stores.AUTHORITY if s.optional},
                         {"claim-corrections", "agent-learnings", "document-validity", "answer-cards",
                          "agent-contradictions"})

    def test_initialization_order_follows_the_table(self):
        self.assertEqual([s.module for s in stores.AUTHORITY if s.init_by_default],
                         ["tools.catalog.catalog_store", "tools.review_events.event_store",
                          "tools.review_events.learnings", "tools.review_events.cards",
                          "tools.review_events.contradictions"])


class AuditLocationTests(unittest.TestCase):
    def test_an_unusable_optional_location_is_reported_not_skipped(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "instance"
            root.mkdir()
            ledger.initialize(root)
            catalog.initialize(root)
            events.initialize(root)
            report = store_audit.audit(root, backups=False)
            self.assertEqual([s["store"] for s in report["stores"]], ["catalog", "review-events", "intake-ledger"])
            with patch.object(corrections, "locations", side_effect=ValueError("unusable")):
                report = store_audit.audit(root, backups=False)
            flagged = {s["store"]: s for s in report["stores"]}["claim-corrections"]
            self.assertFalse(flagged["ok"])
            self.assertFalse(report["ok"])


if __name__ == "__main__":
    unittest.main()
