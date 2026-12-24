"""The authority-store descriptor table (Kata dv2n): one row per store, read by every consumer."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import store_audit
from tools.catalog import catalog_store as catalog
from tools.intake import store as ledger
from tools.review_events import corrections, event_store as events

ROOT = Path(__file__).resolve().parents[1]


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
