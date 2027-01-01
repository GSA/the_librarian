"""The read-only ``corrections`` lookup: what the store holds, paged, with each claim's current drift."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import shutil

from tools.context_index import cli
from tools.review_events import corrections, event_store as events

from tests import test_corrections as base
from tests.support import WorkspaceCase



class StoreCase(WorkspaceCase):
    """A built one-document index with an initialized correction store."""

    def setUp(self):
        super().setUp()
        (self.root / "documents").mkdir()
        self.write(base.POLICY)
        self.config["documents"] = [{"path": "documents/policy.md", "role": "policy", "context": []}]
        self.registration()
        events.initialize(self.root)
        corrections.initialize(self.root)
        self.build()

    write, state, record, resolve, get = (
        base.Corrections.write, base.Corrections.state, base.Corrections.record, base.Corrections.resolve,
        base.Corrections.get)


class CorrectionsLookup(StoreCase):
    def lookup(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--root", str(self.root), "corrections", *args]), 0)
        return json.loads(out.getvalue())

    def test_lists_records_with_status_drift_attribution_and_pages(self):
        first = self.record("req-1")["correction_ids"][0]
        self.record("req-2", claim="Logs are reviewed weekly")
        self.resolve("req-3", "retract", [first], source=None)
        self.write(base.POLICY.replace("30 days", "90 days"))
        self.build()
        found = self.lookup()
        self.assertEqual((found["total_matching"], found["count"]), (3, 3))
        by_id = {item["record"]["correction_id"]: item for item in found["records"]}
        self.assertEqual((by_id[first]["status"], by_id[first]["drift"]), ("resolved", "claim-not-found"))
        self.assertEqual(by_id[first]["resolved_by"], found["records"][2]["record"]["correction_id"])
        self.assertEqual(found["records"][2]["status"], "resolution")
        attribution = found["records"][0]["attribution"]
        self.assertEqual((attribution["origin"], attribution["who"], attribution["source_verified"]),
                         ("claim-correction", "test-runner", False))
        self.assertIn("never change", found["notice"])
        self.assertTrue(found["index_published_at"])
        page = self.lookup("--limit", "2")
        self.assertEqual((page["count"], page["next_after"]), (2, 2))
        self.assertEqual(self.lookup("--limit", "2", "--after", "2")["next_after"], None)

    def test_filters_by_status_and_path_and_refuses_a_stale_index(self):
        self.record("req-1")
        self.assertEqual(self.lookup("--status", "open")["count"], 1)
        self.assertEqual(self.lookup("--status", "resolved")["count"], 0)
        self.assertEqual(self.lookup("--path", "documents/other.md")["count"], 0)
        self.assertEqual(self.lookup("--path", "documents/policy.md")["count"], 1)
        self.config["context_rules"] = {"documents/policy.md": ["documents/other.md"]}  # a whole-index input
        self.save_config()
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--root", str(self.root), "corrections"]), 1)
        self.assertIn("stale", err.getvalue())

    def test_an_absent_store_reads_as_empty(self):
        shutil.rmtree(corrections.locations(self.root)[0])
        found = self.lookup()
        self.assertEqual((found["count"], found["records"], found["store"]), (0, [], "absent"))
