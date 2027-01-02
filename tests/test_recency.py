"""The ranking rule for validity and edition recency (Kata cmdj), on synthetic candidates."""
import unittest

from tools.context_index.recency import Candidate, normalize, rank


def hit(name, relevance, state="current", receipt=1, family=None, date=None):
    return Candidate(name, relevance, state, receipt, family, lambda: date)


class RankingRule(unittest.TestCase):
    def test_current_ranks_ahead_of_a_more_relevant_expired_edition(self):
        found = rank([hit("old", 9, "expired"), hit("late", 5, "not_yet_effective"), hit("new", 4)])
        self.assertEqual(found, ["new", "old", "late"])

    def test_tied_hits_use_the_effective_date_before_the_receipt_number(self):
        found = rank([hit("archive", 5, receipt=90, date="2020-01-01T00:00:00Z"),
                      hit("newer", 5, receipt=2, date="2025-03-01")])
        self.assertEqual(found, ["newer", "archive"])

    def test_an_unknown_date_is_never_guessed(self):
        found = rank([hit("dated", 5, receipt=2, date="2025-03-01"), hit("undated", 5, receipt=9)])
        self.assertEqual(found, ["undated", "dated"])

    def test_near_ties_reorder_only_inside_one_family(self):
        family = [hit("v1", 10.0, receipt=1, family="f", date="2024-01-01"),
                  hit("v2", 9.9, receipt=2, family="f", date="2025-01-01")]
        self.assertEqual(rank(family), ["v2", "v1"])
        other = [hit("a", 10.0, receipt=1, family="f", date="2024-01-01"),
                 hit("b", 9.9, receipt=2, family="g", date="2025-01-01")]
        self.assertEqual(rank(other), ["a", "b"])
        far = [hit("v1", 10.0, family="f", date="2024-01-01"), hit("v2", 5.0, family="f", date="2025-01-01")]
        self.assertEqual(rank(far), ["v1", "v2"])

    def test_an_edition_after_as_of_follows_the_one_in_force(self):
        hits = [hit("v1", 5, receipt=1, date="2024-01-01"), hit("v2", 5, receipt=2, date="2025-01-01")]
        self.assertEqual(rank(hits), ["v2", "v1"])
        self.assertEqual(rank(hits, as_of="2024-06-01"), ["v1", "v2"])

    def test_normalize(self):
        self.assertEqual(normalize("2025-03-01"), "2025-03-01T00:00:00Z")
        self.assertIsNone(normalize("2025-13-01"))
        self.assertIsNone(normalize(None))


if __name__ == "__main__":
    unittest.main()


class IndexedDate(unittest.TestCase):
    def test_only_a_collector_date_is_recorded_on_the_document(self):
        from tools.context_index import renditions
        item = {"format": "text", "path": "x", "sha256": "0" * 64}
        value = {"source": {}, "extractor": {}, "boundary": "", "payload": {"scope": "", "warnings": []}}
        origin = {"collector": {"upstream_effective_at": "2025-03-01T00:00:00Z"}}
        self.assertEqual(renditions._metadata(item, value, "run", None, None, origin)["effective"],
                         {"at": "2025-03-01T00:00:00Z", "basis": "collector-effective-at"})
        self.assertNotIn("effective", renditions._metadata(item, value, "run", None, None, None))
        self.assertNotIn("effective", renditions._metadata(item, value, "run", None, None, {"collector": {}}))
