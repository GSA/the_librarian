"""Kata d30y: what is durably recorded about a file that is not in the selection.

These tests pin the investigation's findings so the design doc's claims stay true: what the
receipts, catalog and reader tools alone leave behind. Kata e3ja added the body-free ``omissions`` ledger
table and the ``omission`` lookup that close the gap; ``tests/test_omission_lookup.py`` covers them.
"""
import json
import subprocess
import sys

from tools.catalog import catalog_store as catalog
from tools.intake import cohort_ingest, store
from tests.test_intake_exclusions import ExcludedCase, exclusions


class OmissionRecords(ExcludedCase):
    def read(self, module, *arguments):
        done = subprocess.run([sys.executable, "-m", module, "--root", str(self.root), *arguments],
                              capture_output=True, text=True, check=True)
        return json.loads(done.stdout)

    def test_only_some_omissions_leave_a_durable_per_path_record(self):
        report = cohort_ingest.ingest(self.root, self.inbox, system="inbox", actor="runner",
                                      exclusions=exclusions.discover(self.root))
        by_path = {e["relative"]: e for e in report["entries"]}
        with store.locked(self.root) as c:
            rows = {r["path"]: r["state"] for r in c.execute("SELECT path, state FROM docs")}
        # Rule-excluded files: a ledger row (state received) and a receipt, but the rule name,
        # which only the ingest report carries, is stored nowhere.
        self.assertEqual(rows["cache/x.pom"], "received")
        self.assertEqual(by_path["cache/x.pom"]["rule"], "maven-cache")
        receipt = by_path["cache/x.pom"]["receipt_id"]
        original = next(r["data"] for r in catalog.read_records(self.root, receipt=receipt)["records"]
                        if r["kind"] == "artifact" and r["data"]["role"] == "original")
        self.assertEqual(original["coverage"], "pending-extraction")
        self.assertNotIn("maven-cache", json.dumps(catalog.read_records(self.root, receipt=receipt)))
        # Classification refusals (needs-reader, needs-runtime, unreadable, empty, skipped, unsafe)
        # get no ledger row and no receipt: they exist only in that run's report.
        refused = {name for name, e in by_path.items()
                   if e["disposition"] in {"needs-reader", "needs-runtime", "unreadable", "empty",
                                           "skipped-asset", "skipped-artifact", "unsafe-path"}}
        self.assertGreaterEqual(len(refused), 7)
        self.assertTrue(refused.isdisjoint(rows))
        self.assertEqual({e["disposition"] for e in by_path.values() if e["relative"] in refused},
                         {"needs-reader", "needs-runtime", "unreadable", "empty", "skipped-asset",
                          "skipped-artifact", "unsafe-path"})
        # The catalog names retained copies, never inbox paths, so a path filter finds nothing.
        for name in ("cache/x.pom", "scan.pdf", "a/broken.doc"):
            self.assertEqual(self.read("tools.context_index.cli", "catalog", "--path=" + name)["count"], 0)

    def test_the_reader_tools_report_an_unselected_path_without_a_reason(self):
        self.qualify()  # publishes the index; the excluded and refused files stay out of it
        self.assertEqual(self.read("tools.context_index.cli", "status")["fresh"], True)
        for command in (("search", "--path=cache/x.pom", "x"), ("search", "--path=scan.pdf", "x"),
                        ("get", "cache/x.pom"), ("get", "scan.pdf")):
            done = subprocess.run([sys.executable, "-m", "tools.context_index.cli", "--root", str(self.root),
                                   *command], capture_output=True, text=True)
            self.assertNotEqual(done.returncode, 0, command)
            self.assertNotRegex(done.stderr, r"maven-cache|received|excluded|needs-", command)
