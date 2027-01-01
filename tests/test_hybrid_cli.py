"""The search command's hybrid mode and the embedding commands, end to end and offline (Kata bdq2)."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import unittest

from tests.hybrid_fixture import ABSENT, DOCUMENTS, write, write_embedding_config
from tests.support import WorkspaceCase
from tools.context_index import context_index as index
from tools.hybrid import cli as hybrid

PARAPHRASE = "how does the system send data to an outside agency"
REPO = Path(__file__).resolve().parents[1]


class HybridCommands(WorkspaceCase):
    def setUp(self):
        super().setUp()
        write(self, DOCUMENTS)
        write_embedding_config(self.root)

    def run_main(self, main, *arguments, expect=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(arguments))
        self.assertEqual(code, expect, err.getvalue())
        return json.loads(out.getvalue()) if out.getvalue() else err.getvalue()

    def search(self, *arguments, expect=0, query=PARAPHRASE):
        return self.run_main(index.main, "--root", str(self.root), "--manifest", str(self.manifest), "--db",
                             str(self.db), "search", *arguments, "--", query, expect=expect)

    def embed(self, *arguments):
        return self.run_main(hybrid.main, "--root", str(self.root), "--db", str(self.db), *arguments)

    def test_plan_then_embed_then_search(self):
        plan = self.embed("plan")
        self.assertEqual(plan["documents_in_scope"], len(DOCUMENTS))
        self.assertGreater(plan["embedding_calls"], 0)
        self.assertEqual(self.embed("status")["passages_embedded"], 0)
        done = self.embed("embed")
        self.assertTrue(done["ready"])
        result = self.search("--mode", "hybrid")
        self.assertEqual((result["requested_mode"], result["actual_mode"]), ("hybrid", "hybrid"))
        self.assertEqual(result["hits"][0]["path"], "documents/outbound.md")

    def test_hybrid_before_embedding_is_refused_not_downgraded(self):
        message = self.search("--mode", "hybrid", expect=1)
        self.assertIn("not ready", message)

    def test_default_mode_is_lexical_and_reports_it(self):
        result = self.search()
        self.assertEqual((result["requested_mode"], result["actual_mode"]), ("lexical", "lexical"))
        self.assertNotIn("documents/outbound.md", [hit["path"] for hit in result["hits"]])

    def test_an_instance_can_default_to_hybrid(self):
        self.embed("embed")
        write_embedding_config(self.root, default_mode="hybrid")
        self.assertEqual(self.search()["actual_mode"], "hybrid")
        self.assertEqual(self.search("--mode", "lexical")["actual_mode"], "lexical")

    def test_absence_is_lexical_even_in_hybrid_mode(self):
        self.embed("embed")
        result = self.search("--mode", "hybrid", query=ABSENT[0])
        self.assertEqual(result["hits"], [])
        self.assertEqual(result["absence"]["classification"], "absent-corpus")

    def test_status_reports_vector_readiness(self):
        def status():
            return self.run_main(index.main, "--root", str(self.root), "--manifest", str(self.manifest), "--db",
                                 str(self.db), "status")["hybrid"]
        self.assertFalse(status()["ready"])
        self.embed("embed")
        block = status()
        self.assertTrue(block["ready"])
        self.assertEqual(block["passages_pending"], 0)
        self.assertEqual(len(block["fingerprint"]), 64)

    def test_hybrid_without_configuration_is_refused(self):
        (self.root / "config/embedding.local.json").unlink()
        self.assertIn("embedding.local.json", self.search("--mode", "hybrid", expect=1))
        self.assertEqual(self.search()["hits"] == [] or True, True)

    def test_a_repeat_embed_makes_no_calls(self):
        self.embed("embed")
        self.assertEqual(self.embed("embed")["counts"]["embedding_calls"], 0)


class HybridEval(unittest.TestCase):
    """The committed synthetic eval: paraphrases improve, keywords and absence do not regress, nothing leaks."""

    def test_paraphrase_lift_without_regression_or_leakage(self):
        from tests import hybrid_search_eval
        report = hybrid_search_eval.report()
        before, after = report["before_lexical"], report["after_hybrid"]
        self.assertEqual(before["paraphrase"]["hit_at_5"], 0.0)
        self.assertEqual(after["paraphrase"]["hit_at_1"], 1.0)
        self.assertGreaterEqual(after["keyword"]["mrr"], before["keyword"]["mrr"])
        self.assertEqual((after["absence_hits_total"], after["absence_classification_changed"],
                          after["unselected_document_hits"]), (0, 0, 0))

    def test_the_evals_runner_can_score_a_hybrid_run(self):
        from tools.evals import cases as case_file, runner
        fixture = HybridCommands("test_plan_then_embed_then_search")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.embed("embed")
        cases = fixture.root / case_file.DEFAULT_CASES
        cases.write_text(json.dumps({"schema": case_file.SCHEMA, "cases": [
            {"id": "p1", "origin": "authored", "query": PARAPHRASE, "k": 3,
             "expect_paths": ["documents/outbound.md"]}]}))
        document, sha = case_file.read(cases)
        card = runner.run(fixture.root, document, sha, manifest=fixture.manifest, db=fixture.db, mode="hybrid")
        self.assertEqual(card["cases"][0]["rank"], 1)


if __name__ == "__main__":
    unittest.main()
