"""Hybrid search: fusion, safety boundaries, incremental vectors and refusals (Kata bdq2). Offline, synthetic."""
from contextlib import closing
import unittest

from tests.hybrid_fixture import ABSENT, CASES, DOCUMENTS, ConceptEmbedder, fake_config, write
from tests.support import WorkspaceCase
from tools.context_index import context_index as index
from tools.review_events import corrections
from tools.review_events import event_store as events
from tools.hybrid import fusion, plan, providers, store as vectors
from tools.hybrid.retriever import HybridRetriever
from tools.substrate import registry
from tools.substrate.errors import RetrieverFailure


class Fusion(unittest.TestCase):
    def test_rrf_scores_and_order(self):
        fused = fusion.fuse([["a", "b", "c"], ["c", "b", "d"]])
        self.assertEqual([item for item, _ in fused], ["c", "b", "a", "d"])
        self.assertAlmostEqual(dict(fused)["c"], 1 / 63 + 1 / 61)

    def test_ties_are_stable_and_a_list_repeat_counts_once(self):
        self.assertEqual([i for i, _ in fusion.fuse([["x", "y"], ["y", "x"]])], ["x", "y"])
        self.assertEqual(dict(fusion.fuse([["a", "a"]]))["a"], 1 / 61)

    def test_low_confidence_goes_last_only_when_asked(self):
        lists = [["a", "b"], ["a", "b"]]
        self.assertEqual([i for i, _ in fusion.fuse(lists, low={"a"}, low_last=True)], ["b", "a"])
        self.assertEqual([i for i, _ in fusion.fuse(lists, low={"a"})], ["a", "b"])


class Fixture(WorkspaceCase):
    documents = DOCUMENTS

    def setUp(self):
        super().setUp()
        self.config_ = fake_config()
        self.embedder = ConceptEmbedder()
        write(self, self.documents)

    def sync(self, config=None, **options):
        config = config or self.config_
        with closing(index.readonly(self.db)) as connection:
            return vectors.sync(connection, self.db, config, self.embedder, **options)

    def retriever(self, connection, config=None, mode="hybrid", **options):
        local = registry.retriever("local", connection=connection, root=self.root)
        return HybridRetriever(local, config=config or self.config_, provider=self.embedder, db=self.db,
                               root=self.root, mode=mode, **options)

    def search(self, query, config=None, limit=5, **filters):
        with closing(index.readonly(self.db)) as connection:
            return self.retriever(connection, config).search(query, limit=limit, filters=filters)


class Retrieval(Fixture):
    def setUp(self):
        super().setUp()
        self.sync()

    def test_paraphrases_found_by_hybrid_not_by_lexical(self):
        for query, expected, tag in CASES:
            if tag != "paraphrase":
                continue
            with closing(index.readonly(self.db)) as connection:
                lexical = self.retriever(connection, mode="lexical").search(query, limit=5)
            self.assertNotIn("documents/" + expected, [h.record["path"] for h in lexical.hits], query)
            hybrid = self.search(query)
            self.assertEqual(hybrid.hits[0].record["path"], "documents/" + expected, query)
            self.assertEqual(hybrid.details["actual_mode"], "hybrid")

    def test_hits_carry_the_ranks_that_produced_them(self):
        hit = self.search("exports records").hits[0]
        self.assertEqual(hit.record["path"], "documents/outbound.md")
        self.assertIn("lexical_rank", hit.record["retrieval"])
        self.assertIn("semantic_rank", hit.record["retrieval"])

    def test_similarity_floor_leaves_unrelated_passages_out(self):
        paths = {h.record["path"] for h in self.search("zzquxvalve").hits}
        self.assertEqual(paths, set())
        strict = fake_config(min_similarity=0.99)
        self.assertEqual(self.search("how does the system send data to an outside agency", config=strict).hits, ())

    def test_lexical_mode_is_the_local_search_unchanged(self):
        with closing(index.readonly(self.db)) as connection:
            wrapped = self.retriever(connection, mode="lexical").search("restore drill", limit=3)
            plain = registry.retriever("local", connection=connection, root=self.root).search("restore drill", limit=3)
        self.assertEqual(wrapped, plain)

    def test_absence_stays_lexical(self):
        with closing(index.readonly(self.db)) as connection:
            report = self.retriever(connection).absence(ABSENT[0])
        self.assertEqual(report["lane"], "lexical")
        self.assertEqual(report["classification"], "absent-corpus")

    def test_path_scope_applies_before_the_limit(self):
        result = self.search("send data to an outside agency", path="documents/leave.md")
        self.assertEqual({h.record["path"] for h in result.hits} - {"documents/leave.md"}, set())


class Boundaries(Fixture):
    """An open claim correction makes the restore document's passage low confidence at read time."""

    def setUp(self):
        super().setUp()
        self.registration()
        events.initialize(self.root)
        corrections.initialize(self.root)
        self.build()
        self.sync()
        claim = "Archive copies are restored each quarter to prove the backups work"
        corrections.append(self.root, [{
            "kind": "dispute", "locator": "documents/restore.md#restore-drill", "claim": claim,
            "summary": "Disputed.", "source": {"type": "question", "question": "How often?",
                                               "answer": "Yearly.", "answered_by": "records-officer",
                                               "answered_on": "2024-05-01"}}],
            "test-runner", "req-1", corrections.status(self.root)["state_token"])

    QUERY = "how do we confirm the archive copies can be restored"

    def paths(self, **filters):
        return [h.record["path"] for h in self.search(self.QUERY, **filters).hits]

    def test_include_keeps_it_and_marks_low_confidence(self):
        result = self.search(self.QUERY)
        self.assertEqual(result.hits[0].record["path"], "documents/restore.md")
        self.assertEqual(result.hits[0].record["confidence"]["level"], "low")

    def test_exclude_removes_it_before_the_limit_and_counts_it(self):
        result = self.search(self.QUERY, limit=1, confidence="exclude")
        self.assertNotIn("documents/restore.md", [h.record["path"] for h in result.hits])
        self.assertTrue(result.excluded)

    def test_last_ranks_it_after_every_normal_hit(self):
        paths = [h.record["path"] for h in self.search(self.QUERY, config=fake_config(min_similarity=-1),
                                                         confidence="last", limit=5).hits]
        self.assertEqual(paths[-1], "documents/restore.md")
        self.assertGreater(len(paths), 1)

    def test_a_deselected_document_never_leaks_from_a_stale_store(self):
        write(self, {k: v for k, v in DOCUMENTS.items() if k != "restore.md"})
        with self.assertRaises(RetrieverFailure):  # the store still holds it: not ready, never served
            self.search(self.QUERY)
        self.sync()
        self.assertNotIn("documents/restore.md", self.paths())


class Incremental(Fixture):
    def test_an_unchanged_publication_makes_no_calls(self):
        first = self.sync()
        self.assertGreater(first["embedding_calls"], 0)
        calls = self.embedder.calls
        again = self.sync()
        self.assertEqual((again["embedding_calls"], again["documents_planned"]), (0, 0))
        self.assertEqual(self.embedder.calls, calls)

    def test_a_changed_document_embeds_only_its_new_text(self):
        self.sync()
        calls = self.embedder.texts
        write(self, {**DOCUMENTS, "leave.md": "# Time away\n\nVacation leave needs approval from two managers.\n"})
        again = self.sync()
        self.assertEqual(again["documents_planned"], 1)
        self.assertEqual(self.embedder.texts - calls, 1)

    def test_a_removed_document_drops_its_passages_and_vectors(self):
        self.sync()
        write(self, {k: v for k, v in DOCUMENTS.items() if k != "leave.md"})
        self.assertEqual(self.sync()["documents_removed"], 1)
        with vectors.readable(self.db) as store:
            self.assertEqual(store.execute("SELECT count(*) FROM passages WHERE path LIKE '%leave%'").fetchone()[0], 0)

    def test_switching_the_model_marks_vectors_stale_and_reembeds(self):
        self.sync()
        other = fake_config(model="concept-v2")
        self.assertNotEqual(other.fingerprint, self.config_.fingerprint)
        with closing(index.readonly(self.db)) as connection, vectors.readable(self.db) as store:
            state = vectors.readiness(connection, store, other)
        self.assertFalse(state["ready"])
        self.assertEqual(state["passages_pending"], state["passages"])
        with self.assertRaises(RetrieverFailure) as caught:
            self.search("restore drill", config=other)
        self.assertEqual(caught.exception.code, "hybrid-unavailable")
        self.sync(other)
        self.assertEqual(len(self.search("restore drill", config=other).hits) > 0, True)
        with vectors.readable(self.db) as store:
            self.assertEqual(store.execute("SELECT count(*) FROM vectors WHERE fingerprint<>?",
                                           (bytes.fromhex(other.fingerprint),)).fetchone()[0], 0)

    def test_lexical_search_survives_a_model_switch(self):
        self.sync()
        with closing(index.readonly(self.db)) as connection:
            hits = self.retriever(connection, fake_config(model="concept-v2"), mode="lexical").search(
                "restore drill", limit=3).hits
        self.assertTrue(hits)

    def test_call_limit_stops_and_reports(self):
        first = self.sync(limit_calls=1)
        self.assertEqual((first["embedding_calls"], first["stopped"]), (1, "call-limit"))
        with self.assertRaises(RetrieverFailure):
            self.search("restore drill")


class Refusals(Fixture):
    def test_hybrid_without_vectors_refuses_and_names_the_fix(self):
        with self.assertRaises(RetrieverFailure) as caught:
            self.search("restore drill")
        self.assertEqual(caught.exception.code, "hybrid-unavailable")
        self.assertIn("not ready", str(caught.exception))

    def test_partial_vectors_refuse(self):
        self.sync(limit_calls=1)
        with self.assertRaises(RetrieverFailure):
            self.search("restore drill")

    def test_a_failing_provider_refuses_instead_of_falling_back(self):
        self.sync()
        self.embedder.fail = "http-503"
        with self.assertRaises(RetrieverFailure) as caught:
            self.search("restore drill")
        self.assertEqual(caught.exception.code, "hybrid-unavailable")

    def test_an_unknown_mode_is_refused(self):
        with closing(index.readonly(self.db)) as connection, self.assertRaises(RetrieverFailure):
            self.retriever(connection).search("x", limit=3, filters={"mode": "semantic"})


class Planning(Fixture):
    def test_plan_counts_without_calling_the_provider(self):
        with closing(index.readonly(self.db)) as connection:
            report = plan.estimate(connection, self.config_)
        self.assertEqual(self.embedder.calls, 0)
        self.assertEqual(report["documents_in_scope"], len(DOCUMENTS))
        self.assertGreaterEqual(report["passages"], report["vectors_needed"])
        self.assertLess(report["store_bytes"]["int8"], report["store_bytes"]["float32"])

    def test_plan_reports_reuse_after_a_sync(self):
        self.sync()
        with closing(index.readonly(self.db)) as connection, vectors.readable(self.db) as store:
            report = plan.estimate(connection, self.config_, store=store)
        self.assertEqual((report["vectors_to_embed"], report["embedding_calls"]), (0, 0))


class Config(unittest.TestCase):
    def test_bad_settings_are_refused(self):
        for bad in ({}, {"schema": providers.SCHEMA}, {"schema": providers.SCHEMA, "extra": 1,
                    "provider": {"kind": "local-hash", "dimension": 16}},
                    {"schema": providers.SCHEMA, "provider": {"kind": "command", "dimension": 16, "model": "m"}},
                    {"schema": providers.SCHEMA, "provider": {"kind": "local-hash", "dimension": 16},
                     "min_similarity": 3}):
            with self.assertRaises(providers.EmbeddingFailure):
                providers.parse(bad)

    def test_fingerprint_pins_model_dimension_and_dtype(self):
        base = fake_config().fingerprint
        self.assertNotEqual(base, fake_config(dtype="int8").fingerprint)
        self.assertNotEqual(base, fake_config(model="x").fingerprint)
        self.assertEqual(base, fake_config(min_similarity=0.9).fingerprint)  # a query-time floor is not identity


if __name__ == "__main__":
    unittest.main()
