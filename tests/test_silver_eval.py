"""Kata fqr3 before/after eval: the Silver projection answers business-process questions search alone cannot."""
import unittest

from tests import silver_eval


class SilverEval(unittest.TestCase):
    def test_the_projection_answers_every_question_and_search_alone_does_not(self):
        report = silver_eval.report()
        self.assertEqual((report["total"], report["after_answered"]), (6, 6))
        self.assertLess(report["before_answered"], report["after_answered"])
        # The questions search cannot join: a CI named only by ID in the incident, and its dependencies.
        for name in ("incident-ci", "incident-ci-dependencies", "ci-work-items"):
            self.assertFalse(report["questions"][name]["before_search_only"], name)
            self.assertTrue(report["questions"][name]["after_silver"], name)


if __name__ == "__main__":
    unittest.main()
