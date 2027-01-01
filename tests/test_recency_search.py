"""Validity- and recency-aware search: current editions first, dates before ingest order (Kata cmdj)."""
from contextlib import closing
import json
import sqlite3
import unittest


from tests.test_validity import ValidityCase


class RecencySearch(ValidityCase):
    """D1 (the selected rendition), D2 and D3 carry the same text, so relevance ties exactly."""

    def paths(self, as_of=None, low="include"):
        return [hit["path"] for hit in self.search(as_of, low)["hits"]]

    def set_effective(self, path, stamp):
        with closing(sqlite3.connect(self.db)) as db:
            payload = json.loads(db.execute("SELECT payload FROM rendition_documents WHERE path=?", (path,)).fetchone()[0])
            payload["effective"] = {"at": stamp, "basis": "collector-effective-at"}
            db.execute("UPDATE rendition_documents SET payload=? WHERE path=?", (json.dumps(payload), path))
            db.commit()

    def test_without_dates_the_newest_receipt_still_wins_a_tie(self):
        self.assertEqual(self.paths(), [self.newest, self.new, self.old])

    def test_current_editions_outrank_an_expired_one_with_a_later_receipt(self):
        self.declare("req-1", receipt="D3", effective_to="2025-01-31", superseded_by=["D1"])
        found = self.paths("2025-02-01")
        self.assertEqual(found[-1], self.newest)
        self.assertEqual(self.paths("2025-02-01", "exclude").count(self.newest), 0)

    def test_a_historical_as_of_surfaces_the_edition_in_force_then(self):
        self.declare("req-1", receipt="D1", effective_to="2025-01-31", superseded_by=["D2"])
        self.declare("req-2", receipt="D2", effective_from="2025-02-01")
        self.declare("req-3", receipt="D3", effective_from="2026-01-01")
        self.assertEqual(self.paths("2025-01-15")[0], self.old)
        self.assertEqual(self.paths("2025-03-01")[0], self.new)
        self.assertEqual(self.paths("2026-06-01")[0], self.newest)

    def test_an_upstream_effective_date_outranks_a_later_ingested_archive(self):
        self.set_effective(self.old, "2025-06-01T00:00:00Z")
        self.set_effective(self.newest, "2020-01-01T00:00:00Z")  # the archive: highest receipt, oldest date
        self.set_effective(self.new, "2024-01-01T00:00:00Z")
        self.assertEqual(self.paths(), [self.old, self.new, self.newest])

    def test_an_expired_hit_names_its_newer_version_and_it_resolves_through_get(self):
        self.declare("req-1", receipt="D3", effective_to="2025-01-31", superseded_by=["D2"])
        hit = next(h for h in self.search("2025-02-01")["hits"] if h["path"] == self.newest)
        newer = hit["validity"]["newer_version"]
        self.assertEqual(newer, self.new)
        self.assertEqual(self.piece("2025-02-01", newer)["path"], newer)
        current = next(h for h in self.search("2025-02-01")["hits"] if h["path"] == self.new)
        self.assertNotIn("newer_version", current["validity"])


class Eval(unittest.TestCase):
    def test_the_synthetic_family_eval_improves_hit_at_1_with_no_historical_regression(self):
        from tests import recency_eval
        found = recency_eval.report()
        self.assertGreater(found["after"]["hit_at_1"], found["before"]["hit_at_1"])
        self.assertEqual(found["historical_regressions"], 0)
