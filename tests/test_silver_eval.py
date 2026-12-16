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

    def test_new_tickets_after_a_build_are_pending_and_never_refuse_old_reads(self):
        later = silver_eval.report()["after_new_tickets"]
        self.assertEqual(later["old_questions_still_answered"], 6)
        self.assertEqual((later["reported_pending"], later["new_tickets_visible_before_build"]), (3, 0))
        self.assertEqual((later["new_tickets_projected_after_build"], later["pending_after_build"]), (3, 0))
        self.assertEqual((later["refused_reads_before_rule"], later["refused_reads_after"]), (6, 0))


if __name__ == "__main__":
    unittest.main()
