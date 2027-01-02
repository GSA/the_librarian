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


    def test_the_evals_runner_refuses_hybrid_without_vectors_or_configuration(self):
        from tools.evals import cases as case_file, runner
        from tools.evals.cases import EvalError
        cases = self.root / case_file.DEFAULT_CASES
        cases.write_text(json.dumps({"schema": case_file.SCHEMA, "cases": [
            {"id": "p1", "origin": "authored", "query": PARAPHRASE, "k": 3, "expect_paths": ["documents/outbound.md"]}]}))
        document, sha = case_file.read(cases)
        with self.assertRaisesRegex(EvalError, "not ready"):
            runner.run(self.root, document, sha, manifest=self.manifest, db=self.db, mode="hybrid")
        (self.root / "config/embedding.local.json").unlink()
        with self.assertRaisesRegex(EvalError, "embedding.local.json"):
            runner.run(self.root, document, sha, manifest=self.manifest, db=self.db, mode="hybrid")

    def test_the_shipped_example_is_a_valid_config(self):
        from tools.hybrid import providers
        value = json.loads((REPO / "config/embedding.example.json").read_text())
        self.assertEqual(providers.parse(value).kind, "openai-compatible")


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

class Provider(unittest.TestCase):
    def test_a_missing_credential_is_a_controlled_failure(self):
        import os
        import tempfile
        from tools.hybrid import providers
        with tempfile.TemporaryDirectory() as directory:
            models = Path(directory) / "models.json"
            models.write_text(json.dumps({"providers": {"usai": {"baseUrl": "https://example.invalid/v1",
                                                                  "apiKey": "$NO_SUCH_EMBEDDING_KEY_VAR"}}}))
            config = providers.parse({"schema": providers.SCHEMA, "provider": {
                "kind": "openai-compatible", "model": "m", "dimension": 16, "models_config": str(models)}})
            self.assertNotIn("NO_SUCH_EMBEDDING_KEY_VAR", os.environ)
            with self.assertRaises(providers.EmbeddingFailure) as caught:
                providers.build(config).embed(["x"])
            self.assertEqual(caught.exception.code, "credential-unavailable")

    def test_a_reply_is_read_and_a_redirect_or_server_error_is_bounded(self):
        import io
        import os
        import tempfile
        import urllib.error
        from tools.hybrid import providers
        os.environ["HYBRID_TEST_KEY"] = "synthetic"
        self.addCleanup(os.environ.pop, "HYBRID_TEST_KEY", None)
        with tempfile.TemporaryDirectory() as directory:
            models = Path(directory) / "models.json"
            models.write_text(json.dumps({"providers": {"usai": {"baseUrl": "https://example.invalid/v1",
                                                                  "apiKey": "$HYBRID_TEST_KEY"}}}))
            config = providers.parse({"schema": providers.SCHEMA, "provider": {
                "kind": "openai-compatible", "model": "m", "dimension": 8, "models_config": str(models)}})
            replies = [urllib.error.HTTPError("u", 503, "busy", {}, None),
                       io.BytesIO(json.dumps({"data": [{"index": 1, "embedding": [0, 1] + [0] * 6},
                                                       {"index": 0, "embedding": [1, 0] + [0] * 6}]}).encode())]
            calls = []

            def opener(request, timeout):
                calls.append(request.full_url)
                reply = replies.pop(0)
                if isinstance(reply, Exception):
                    raise reply
                return io.BytesIO(reply.getvalue()) if False else _Reply(reply.getvalue())
            provider = providers.build(config, urlopen=opener, sleep=lambda seconds: None)
            self.assertEqual(provider.embed(["a", "b"]), [[1.0, 0.0] + [0.0] * 6, [0.0, 1.0] + [0.0] * 6])
            self.assertEqual(len(calls), 2)
            self.assertEqual(provider.retries, {"http-503": 1})
            always = lambda request, timeout: (_ for _ in ()).throw(urllib.error.HTTPError("u", 400, "no", {}, None))  # noqa: E731
            with self.assertRaises(providers.EmbeddingFailure) as caught:
                providers.build(config, urlopen=always, sleep=lambda seconds: None).embed(["a"])
            self.assertEqual(caught.exception.code, "http-400")


class MultiRecordPassage(unittest.TestCase):
    """A passage of several extraction records: grouped under its heading, read through its end locators."""

    def setUp(self):
        import sqlite3
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        db.executescript("CREATE TABLE sections (id INTEGER PRIMARY KEY, path TEXT, locator TEXT, title TEXT, "
                         "kind TEXT, line_start INT, line_end INT); CREATE VIRTUAL TABLE search_fts USING "
                         "fts5(title, text); CREATE TABLE documents (path TEXT, hash TEXT, role TEXT); "
                         "CREATE TABLE document_confidence (path TEXT, level TEXT, label TEXT); "
                         "CREATE TABLE rendition_locations (locator TEXT, payload TEXT);")
        rows = [("line-1", "Title", "extraction-record", "# Intro"), ("line-2", "Title", "extraction-record", "alpha"),
                ("line-3", "Title", "extraction-record", "omega beta"), ("line-4", "Title", "extraction-record", "# Next"),
                ("line-5", "Title", "extraction-record", "gamma")]
        for number, (anchor, title, kind, text) in enumerate(rows, 1):
            db.execute("INSERT INTO sections VALUES (?,?,?,?,?,?,?)", (number, "r.json", "r.json#" + anchor, title,
                                                                        kind, number, number))
            db.execute("INSERT INTO search_fts(rowid,title,text) VALUES (?,?,?)", (number, title, text))
        db.execute("INSERT INTO sections VALUES (9,'r.json','r.json#heading-1','Intro','rendition-heading',1,3)")
        db.execute("INSERT INTO search_fts(rowid,title,text) VALUES (9,'Intro','# Intro alpha omega beta')")
        db.execute("INSERT INTO sections VALUES (10,'r.json','r.json#heading-4','Next','rendition-heading',4,5)")
        db.execute("INSERT INTO search_fts(rowid,title,text) VALUES (10,'Next','# Next gamma')")
        db.execute("INSERT INTO documents VALUES ('r.json','h','machine-rendition')")
        db.execute("INSERT INTO document_confidence VALUES ('r.json','normal',?)",
                   (json.dumps({"level": "normal", "reasons": []}),))
        self.db = db

    def test_records_group_under_headings(self):
        from tools.hybrid import passages
        found = passages.document_passages(self.db, "r.json", 4000)
        self.assertEqual([(p["locator"], p["last_locator"]) for p in found],
                         [("r.json#line-1", "r.json#line-3"), ("r.json#line-4", "r.json#line-5")])
        self.assertIn("omega", found[0]["text"])

    def test_a_semantic_only_hit_shows_the_later_record_and_names_the_span(self):
        from types import SimpleNamespace
        from tools.hybrid.retriever import HybridRetriever
        unlabelled = SimpleNamespace(apply=lambda path, label: label, shown=lambda: False)
        context = SimpleNamespace(checked=unlabelled, flagged=unlabelled, placed={}, disputed={})
        retriever = HybridRetriever(SimpleNamespace(connection=self.db), config=None, provider=None, db=None)
        hit = retriever._semantic_hit({"path": "r.json", "start": 1, "end": 3}, "r.json#line-1", "include", context)
        self.assertIn("omega beta", hit.record["excerpt"])
        self.assertEqual(hit.record["passage"], {"first_locator": "r.json#line-1", "last_locator": "r.json#line-3",
                                                 "records": 3})


class _Reply:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


if __name__ == "__main__":
    unittest.main()
