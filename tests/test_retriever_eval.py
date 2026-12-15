"""Kata qmpw before/after eval: the Retriever port changes no search result.

The golden was produced by ``python -m tests.retriever_eval`` on the commit before the port. The report
holds per-search envelope hashes, ranked locators, confidence levels, absence classes and the evals scorecard
aggregates for a synthetic corpus; it must stay identical.
"""
import json
from pathlib import Path
import unittest

from tests import retriever_eval

GOLDEN = Path(__file__).parent / "retriever_eval_golden.json"


class RetrieverEval(unittest.TestCase):
    def test_the_report_is_identical_to_the_one_recorded_before_the_port(self):
        self.maxDiff = None
        self.assertEqual(retriever_eval.report(), json.loads(GOLDEN.read_text()))

    def test_the_eval_covers_absence_exclusion_paths_and_every_low_confidence_mode(self):
        searches = json.loads(GOLDEN.read_text())["searches"]
        self.assertEqual({entry["absence"] for entry in searches.values()} - {None},
                         {"absent-corpus", "absent-partial", "present-uncombined"})
        self.assertEqual({entry["filtered"] for entry in searches.values()} - {None}, {"low-confidence-excluded"})
        self.assertTrue(any(entry["excluded"] for entry in searches.values()))


if __name__ == "__main__":
    unittest.main()
