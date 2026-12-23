"""Measured retrieval comparison and passage scoring (Kata batn): the outcomes that change a result.

For internal maintainers and search users reading an offline evidence report. A hybrid tier passes only when every
request really ran as hybrid with complete coverage; absence refusals, wrong sections, stale and missing citations
and an empty passage set are reported as what they are, never as a pass."""
import contextlib
import io
import json
import tempfile
import unittest

from tests import docbank_daemon, retrieval_compare_eval as scripted
from tools.substrate import retrieval_compare, retrieval_observe as observed, retrieval_passages


class ModeStatus(unittest.TestCase):
    def request(self, actual="hybrid", degradations=(), coverage="complete"):
        return {"actual_mode": actual, "degradations": list(degradations),
                "coverage": {"state": coverage, "scoped_documents": 3, "complete_documents": 3}}

    def status(self, *requests, requested="hybrid", failed=False, backend="docbank"):
        return observed.mode_status(backend, requested, {"requests": list(requests)}, failed)

    def test_only_a_request_that_ran_as_asked_with_complete_coverage_is_verified(self):
        self.assertEqual(self.status(self.request()), "verified")
        self.assertEqual(self.status(self.request("lexical", ["semantic_unavailable"])), "fallback")
        self.assertEqual(self.status(self.request(degradations=["semantic_index_building"])), "degraded")
        self.assertEqual(self.status(self.request(coverage="incomplete")), "incomplete")
        self.assertEqual(self.status(self.request(), self.request("lexical")), "mixed")
        self.assertEqual(self.status(), "no-request")
        self.assertEqual(self.status(self.request(), failed=True), "failed")

    def test_a_lexical_request_does_not_need_semantic_coverage(self):
        self.assertEqual(self.status(self.request("lexical", coverage="unknown"), requested="lexical"), "verified")
        self.assertEqual(self.status(self.request("hybrid"), requested="lexical"), "fallback")


class Repeats(unittest.TestCase):
    def test_a_repeat_pass_that_fell_back_keeps_the_tier_from_verifying(self):
        class Flaky:
            calls = 0
            lanes = frozenset({"hybrid"})

            def search(self, query, *, limit, filters=None):
                Flaky.calls += 1
                actual = "hybrid" if Flaky.calls <= 2 else "lexical"
                request = {"actual_mode": actual, "degradations": [], "coverage": {
                    "state": "complete", "scoped_documents": 1, "complete_documents": 1}}
                return type("R", (), {"hits": (), "filtered": None, "details": {"requests": [request]}})()

        ctx = type("C", (), {"docbank": Flaky(), "state": type("S", (), {"stale": {}})(),
                             "selected": lambda self: []})()
        case = {"id": "k", "origin": "authored", "query": "q", "k": 10, "expect_paths": ["a.md"]}
        tier = retrieval_compare.run_tier(ctx, "docbank-hybrid", [case], {"passes": 2})
        self.assertEqual((tier["verified"], tier["requests"]), (False, {"fallback": 1, "verified": 2}))


class Judging(unittest.TestCase):
    def tier(self, **changes):
        return {"known_item_cases": 10, "verified": True, "mrr": 0.9, "hit_at_10": 1.0, "recall_at_10": 1.0,
                "absence_accuracy": 1.0, "leakage": 0, "below_floor": 0, "must_not_violations": 0, "errors": 0,
                "probe_failures": 0, "p95_ms": 5.0, "confidence_cases": 0, "confidence_match_rate": None, **changes}

    def test_equal_numbers_without_a_verified_mode_are_not_a_pass(self):
        baseline = self.tier()
        self.assertEqual(retrieval_compare.judge("docbank-hybrid", self.tier(), baseline, retrieval_compare.parity.TOLERANCE)[1], "pass")
        failures, status = retrieval_compare.judge("docbank-hybrid", self.tier(verified=False), baseline,
                                                   retrieval_compare.parity.TOLERANCE)
        self.assertEqual((status, failures), ("fail", ["mode-not-verified"]))

    def test_a_required_confidence_label_that_was_wrong_fails_even_when_ranking_is_equal(self):
        failures, status = retrieval_compare.judge(
            "docbank-lexical", self.tier(confidence_cases=4, confidence_match_rate=0.75), self.tier(),
            retrieval_compare.parity.TOLERANCE)
        self.assertEqual((status, failures), ("fail", ["confidence-mismatch"]))

    def test_no_known_item_cases_is_unproven_not_a_pass(self):
        baseline = self.tier(known_item_cases=0)
        self.assertEqual(retrieval_compare.judge("docbank-lexical", baseline, baseline,
                                                 retrieval_compare.parity.TOLERANCE)[1], "unproven")


class Passages(unittest.TestCase):
    def case(self, **changes):
        return {"id": "c", "paths": ["a.md"], "claim": "The ceiling is nine units", "query": "ceiling", **changes}

    def test_zero_evaluated_passages_is_unproven_and_a_silent_binding_of_a_missing_citation_fails(self):
        self.assertEqual(retrieval_passages.verdict({"evaluated": 0, "observed": {}}), "unproven")
        silent = {"evaluated": 1, "observed": {"correct": 1}, "mismatched": 1, "silently_bound": 1}
        self.assertEqual(retrieval_passages.verdict(silent), "fail")

    def test_a_case_without_a_claim_to_hold_is_refused(self):
        for bad in ({"claim": "!!!"}, {"paths": []}, {"expect": "stale"}, {"locators": {"other": "a.md#x"}},
                    {"locator": "b.md#x"}, {"query": None, "locator": None}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                retrieval_passages.validate({"schema": retrieval_passages.SCHEMA, "cases": [self.case(**bad)]})
        self.assertEqual(len(retrieval_passages.validate(
            {"schema": retrieval_passages.SCHEMA, "cases": [self.case(locator="a.md#x", expect="stale")]})), 1)


class Sections(unittest.TestCase):
    """``read_section`` over a scripted retriever: a claim in a child never makes its parent, or the document root,
    the cited passage."""

    class Doc:
        TEXT = {"a.md": "Preamble line.\n## Limits\nThe ceiling is nine units.\n### Fine print\nOnly on Fridays.\n",
                "a.md#limits": "## Limits\nThe ceiling is nine units.\n### Fine print\nOnly on Fridays.\n",
                "a.md#limits/fine": "### Fine print\nOnly on Fridays.\n"}

        def get(self, locator, **_):
            return {"pieces": [{"text": self.TEXT[locator], "reasons": ["selected-section"]}]}

        def outline(self, locator):
            return {"sections": [{"locator": name} for name in self.TEXT if name.startswith("a.md#")]}

    def holds(self, locator, claim):
        text, status = retrieval_passages.read_section(self.Doc(), locator)
        return status == "ok" and retrieval_passages.support.holds(text, claim)

    def test_a_claim_held_only_by_a_descendant_is_not_the_parents_or_the_roots(self):
        self.assertTrue(self.holds("a.md", "Preamble line"))
        self.assertFalse(self.holds("a.md", "The ceiling is nine units"))
        self.assertTrue(self.holds("a.md#limits", "The ceiling is nine units"))
        self.assertFalse(self.holds("a.md#limits", "Only on Fridays"))
        self.assertTrue(self.holds("a.md#limits/fine", "Only on Fridays"))


class Command(unittest.TestCase):
    def test_a_refused_input_exits_2_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(retrieval_compare.main(["--root", directory, "--cases", "missing.json"]), 2)


@unittest.skipUnless(docbank_daemon.binary(), docbank_daemon.SKIP)
class Scenarios(unittest.TestCase):
    """Synthetic before/after on a scratch daemon: the same ranking, scored under each reported mode."""

    @classmethod
    def setUpClass(cls):
        cls.result = scripted.report()["after"]

    def tier(self, scenario, name):
        return self.result[scenario]["tiers"][name]

    def test_a_hybrid_tier_passes_only_when_it_was_verified_hybrid(self):
        self.assertEqual(self.tier("hybrid-verified", "docbank-hybrid")["status"], "pass")
        for scenario, mode in (("hybrid-fell-back-to-keyword", "fallback"), ("hybrid-mixed-tiers", "mixed"),
                               ("hybrid-incomplete-coverage", "incomplete")):
            with self.subTest(scenario=scenario):
                tier = self.tier(scenario, "docbank-hybrid")
                self.assertEqual(tier["status"], "fail")
                self.assertTrue(tier["metrics_within_tolerance"], "the numbers alone looked fine")
                self.assertEqual(set(tier["requests"]), {mode})
        refused = self.tier("hybrid-refused-by-daemon", "docbank-hybrid")
        self.assertEqual((refused["status"], set(refused["requests"])), ("fail", {"failed"}))

    def test_the_keyword_budget_is_reported_apart_and_fails_a_tier_only_when_enforced(self):
        for tier in self.result["lexical-only"]["tiers"].values():
            self.assertEqual((tier["keyword_samples"], tier["keyword_within"], tier["keyword_enforced"]),
                             (24, True, False))
        reported, enforced = (self.result[name]["tiers"] for name in ("keyword-budget-reported-only",
                                                                        "keyword-budget-enforced"))
        self.assertEqual({t["status"] for t in reported.values()}, {"pass"})
        self.assertEqual({t["keyword_within"] for t in reported.values()}, {False})
        self.assertEqual({t["status"] for t in enforced.values()}, {"fail"})
        self.assertIn("keyword-budget", enforced["docbank-lexical"]["failures"])

    def test_without_the_hybrid_option_no_hybrid_tier_is_measured(self):
        self.assertEqual(set(self.result["lexical-only"]["tiers"]), {"local-lexical", "docbank-lexical"})

    def test_an_absence_the_backend_refuses_is_reported_as_refused_not_as_correct_or_wrong(self):
        tier = self.tier("absence-coverage-refused", "docbank-lexical")
        self.assertEqual(tier["absence"], {"correct": 0, "incorrect": 0, "refused": 4, "error": 0})
        self.assertEqual((tier["status"], tier["errors"]), ("fail", 0))

    def test_the_runners_denominators_are_reported_and_leakage_stays_zero(self):
        report = self.result["lexical-only"]
        self.assertEqual(report["denominators"], {"cases": 28, "known": 24, "absence": 4, "other": 0, "cutoff": 10})
        self.assertEqual({t["leakage"] for t in report["tiers"].values()}, {0})

    def test_a_right_document_with_the_wrong_section_is_not_a_passage_hit_and_a_bad_citation_is_never_bound(self):
        passages = self.result["lexical-only"]["passages"]
        for name in ("local-lexical", "docbank-lexical"):
            search = passages["search"][name]
            self.assertEqual((search["observed"], search["document_hit_at_k"]), ({"correct": 2, "wrong-section": 1}, 1.0))
            self.assertLess(search["hit_at_k"], search["document_hit_at_k"])
        for backend in ("local", "docbank"):  # the stale and the missing citation are reported as such
            observed_citations = passages["citation"][backend]["observed"]
            self.assertEqual((observed_citations["stale"], observed_citations["missing"],
                              observed_citations["wrong-section"]), (1, 1, 1))
            self.assertEqual(passages["citation"][backend]["status"], "pass")

    def test_zero_passages_leave_the_whole_report_unproven(self):
        report = self.result["no-passages"]
        self.assertEqual((report["status"], report["passages"]["status"]), ("unproven", "unproven"))

    def test_the_report_holds_numbers_only(self):
        text = json.dumps(self.result)
        for private in (".md", "documents/", "ceiling", "quartzite"):
            self.assertNotIn(private, text)


if __name__ == "__main__":
    unittest.main()
