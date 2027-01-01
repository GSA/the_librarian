"""Document-date and edition-family dry-run reports (Kata cmdj), on synthetic fixtures."""
import contextlib
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from tools.intake import cohort, edition_dates, editions
from tools.review_events import validity
from tests.test_intake_cohort import CohortCase, tree

BODY = b"".join(b"Step %d: confirm the synthetic gateway setting %d before release.\n" % (n, n) for n in range(30))


def policy(version, effective, extra=b""):
    head = b"# Gateway policy\nEffective: " + effective.encode() + b"\n" if effective else b"# Gateway policy\n"
    return head + BODY + extra


FILES = {
    "docs/Gateway_Policy_v1.md": policy(1, "2024-01-15"),
    "docs/Gateway_Policy_v2.md": policy(2, "2025-03-01", b"Step 31: a new check.\n"),
    "archive/Gateway Policy v3.md": policy(3, "2025-09-10", b"Step 31: a new check.\nStep 32: another.\n"),
    "copies/renamed requirements sheet.md": policy(3, "2025-09-10", b"Step 31: a new check.\nStep 32: another.\n"),
    "docs/Unrelated_v1.md": b"# Menu\n" + b"".join(b"Lunch item %d is soup.\n" % n for n in range(30)),
    "docs/Unrelated_v2.md": b"# Menu\n" + b"".join(b"Dinner item %d is pasta.\n" % n for n in range(30)),
    "docs/Readme.md": b"# Readme\nNo date here.\n",
}


class EditionCase(CohortCase):
    def setUp(self):
        super().setUp()
        self.files = Path(self.temp.name) / "editions"
        for name, raw in FILES.items():
            (self.files / name).parent.mkdir(parents=True, exist_ok=True)
            (self.files / name).write_bytes(raw)
        cohort.ingest(self.root, self.files, system="inbox-edition", actor="cohort-runner")

    def main(self, *arguments):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cohort.main([*arguments, "--root", str(self.root)])
        return code, json.loads(out.getvalue())


class DocumentDates(EditionCase):
    def test_counts_every_basis_and_never_guesses_a_date(self):
        report = edition_dates.report(self.root)
        counts = report["counts"]
        self.assertEqual((counts["documents"], counts["explicit-document-date"], counts["catalog-ingested-at"]),
                         (7, 4, 3))
        self.assertEqual(counts["collector-effective-at"], 0)
        undated = [e for e in report["entries"] if e["basis"] == "catalog-ingested-at"]
        self.assertTrue(all(e["effective_date"] is None for e in undated))

    def test_a_collector_date_in_the_sidecar_is_used_first(self):
        origin = {"collector": {"upstream_effective_at": "2023-05-04T10:00:00Z"}}
        with patch.object(edition_dates, "sidecar_origin", lambda root, original: origin):
            found = edition_dates.document_date(self.root, edition_dates.rows(self.root)[0])
        self.assertEqual(found, ("2023-05-04", "collector-effective-at", None))

    def test_two_different_dates_in_one_document_are_ambiguous(self):
        self.assertEqual(edition_dates.explicit_date(["Effective: 2025-01-01", "Effective date: 2025-02-01"]),
                         (None, "ambiguous"))
        self.assertEqual(edition_dates.explicit_date(["Effective: 2025-13-40"]), (None, "ambiguous"))
        self.assertEqual(edition_dates.explicit_date(["Effective: 2025-01-01", "effective date: 2025-01-01"]),
                         ("2025-01-01", None))

    def test_the_command_is_a_dry_run_that_writes_only_what_it_is_told_to(self):
        before = tree(self.root)
        code, summary = self.main("document-dates")
        self.assertEqual((code, summary["counts"]["explicit-document-date"]), (0, 4))
        self.assertNotIn("entries", summary)
        self.assertEqual(before, tree(self.root))
        out = Path(self.temp.name) / "dates"
        self.main("document-dates", "--declarations-dir", str(out))
        written = json.loads(next(out.glob("*.json")).read_text())
        self.assertEqual(written["schema"], "document-validity-v1")
        self.assertEqual(len(validity.validity_file(written)), 4)


class EditionFamilies(EditionCase):
    def test_a_family_is_confirmed_by_content_and_a_renamed_copy_joins_it(self):
        report = editions.report(self.root)
        self.assertEqual(report["counts"]["families"], 1)
        family = report["entries"][0]
        self.assertEqual(family["status"], "ordered")
        self.assertEqual([e["versions"] for e in family["editions"]], [[(1, 0)], [(2, 0)], [(3, 0)]])
        self.assertEqual(len(family["editions"][2]["paths"]), 2)  # v3 and the renamed copy are one edition

    def test_generic_names_with_different_content_are_not_a_family(self):
        paths = {path for entry in editions.report(self.root)["entries"]
                 for edition in entry["editions"] for path in edition["paths"]}
        self.assertFalse(any("Unrelated" in path or "Readme" in path for path in paths))

    def test_declarations_are_valid_end_before_the_next_edition_and_name_its_receipts(self):
        report = editions.report(self.root)
        drafts = validity.validity_file({"schema": "document-validity-v1", "declarations": report["declarations"]})
        self.assertEqual(len(drafts), 2)
        first = next(d for d in drafts if d["effective_to"] == "2025-02-28")
        second = next(d for d in drafts if d["effective_to"] == "2025-09-09")
        self.assertEqual(len(first["superseded_by"]), 1)
        self.assertEqual(len(second["superseded_by"]), 2)
        validity.replay([{**d, "validity_id": "val-" + f"{n:020x}", "actor": "test-runner",
                          "recorded_at": "2026-01-01T00:00:00Z", "source_receipt_id": None,
                          "effective_from": d["effective_from"]} for n, d in enumerate(drafts)])

    def test_editions_without_dates_or_with_conflicting_signals_are_listed_not_declared(self):
        first = {"sha256": "a", "receipts": ["D1"], "paths": ["a"], "versions": {(1, 0)}, "dates": set()}
        second = {"sha256": "b", "receipts": ["D2"], "paths": ["b"], "versions": {(2, 0)}, "dates": set()}
        self.assertEqual(editions.order([second, first])[1], "ordered-undated")
        first["dates"], second["dates"] = {"2025-05-01"}, {"2025-01-01"}
        self.assertEqual(editions.order([first, second])[1], "conflicting")
        self.assertEqual(editions.order([{**first, "versions": set()}, second])[1], "ordered")

    def test_the_report_changes_nothing(self):
        before = tree(self.root)
        code, summary = self.main("editions")
        self.assertEqual((code, summary["counts"]["families"], summary["counts"]["declarable"]), (0, 1, 2))
        self.assertEqual(before, tree(self.root))


if __name__ == "__main__":
    unittest.main()
