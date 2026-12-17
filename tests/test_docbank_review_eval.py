"""Kata 34vb review-finding eval gate: every scenario is handled correctly (skips without a docbank binary)."""
import unittest

from tests import docbank_daemon, docbank_review_eval


@unittest.skipUnless(docbank_daemon.binary(), docbank_daemon.SKIP)
class DocbankReviewEval(unittest.TestCase):
    def test_every_review_scenario_is_handled_correctly(self):
        result = docbank_review_eval.report()
        wrong = sorted(name for name, value in result.items() if isinstance(value, dict) and not value["correct"])
        self.assertEqual(wrong, [])
        self.assertEqual(result["correct"], result["scenarios"])


if __name__ == "__main__":
    unittest.main()
