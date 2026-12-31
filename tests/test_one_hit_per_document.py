"""Search returns one hit per document unless a path scopes it (Kata qbft).

Synthetic documents only. The shipped surface is the ``search`` command, so most checks run it end to end;
``more_in_document`` and the paths that must stay unchanged are checked at the retriever."""
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import unittest

from tests import one_hit_per_document_eval as measured
from tests.support import WorkspaceCase
from tools.context_index import context_index as index
from tools.substrate import registry
from tools.substrate.errors import RetrieverFailure
from tools.substrate.one_per_document import OnePerDocument

DOCUMENTS = {
    "runbook.md": "# Runbook\n\nGateway failover steps.\n\n"
                  "## Primary\n\nGateway failover primary gateway failover.\n\n"
                  "## Secondary\n\nGateway failover secondary gateway failover.\n\n"
                  "## Drill\n\nGateway failover drill gateway failover.\n",
    "faq.md": "# FAQ\n\n## Timing\n\nThe gateway failover takes about a minute when the pool is healthy.\n",
    "notes.md": "# Notes\n\nA long aside about many other subjects, with one passing remark that gateway "
                "failover is rare in practice, before returning to the other subjects.\n",
}


class OneHitPerDocument(WorkspaceCase):
    def setUp(self):
        super().setUp()
        (self.root / "documents").mkdir()
        for name, text in DOCUMENTS.items():
            (self.root / "documents" / name).write_text(text)
        self.config["documents"] = [{"path": f"documents/{name}", "role": "toolkit-documentation", "context": []}
                                    for name in DOCUMENTS]
        self.build()

    def command(self, *arguments):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = index.main(["--root", str(self.root), "--manifest", str(self.manifest), "--db", str(self.db),
                               *arguments])
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue())

    def search(self, *arguments, query="gateway failover"):
        return self.command("search", *arguments, "--", query)

    def retrieve(self, *, grouped, limit=10, path=None, query="gateway failover", **filters):
        with closing(index.readonly(self.db)) as connection:
            retriever = registry.retriever("local", connection=connection, root=self.root)
            if grouped:
                retriever = OnePerDocument(retriever)
            return retriever.search(query, limit=limit, filters={"path": path, **filters})

    def test_one_document_does_not_fill_the_results(self):
        paths = [hit["path"] for hit in self.search("--limit", "3")["hits"]]
        self.assertEqual(sorted(paths), sorted(f"documents/{name}" for name in DOCUMENTS))

    def test_a_hit_says_how_many_more_sections_of_its_document_matched(self):
        hits = {hit["path"]: hit for hit in self.search()["hits"]}
        every = self.search("--path", "documents/runbook.md")["hits"]
        self.assertGreater(len(every), 1)
        self.assertEqual(hits["documents/runbook.md"]["more_in_document"], len(every) - 1)
        self.assertNotIn("more_in_document", hits["documents/faq.md"])

    def test_the_count_is_exact_when_the_ranked_window_is_full(self):
        many = "\n".join(f"## Part {n}\n\nGateway failover part {n}.\n" for n in range(60))
        (self.root / "documents" / "long.md").write_text("# Long\n\n" + many)
        self.config["documents"].append({"path": "documents/long.md", "role": "toolkit-documentation",
                                         "context": []})
        self.build()
        hits = {hit["path"]: hit for hit in self.search()["hits"]}
        self.assertEqual(hits["documents/long.md"]["more_in_document"], 49)  # counted up to 49: "49 or more"
        self.assertEqual(hits["documents/runbook.md"]["more_in_document"], 3)

    def test_a_path_scoped_search_keeps_every_section_and_counts_nothing(self):
        every = self.search("--path", "documents/runbook.md")["hits"]
        self.assertGreater(len({hit["locator"] for hit in every}), 1)
        self.assertTrue(all(hit["path"] == "documents/runbook.md" for hit in every))
        self.assertTrue(all("more_in_document" not in hit for hit in every))

    def test_the_limit_still_bounds_the_documents_returned(self):
        self.assertEqual(len(self.search("--limit", "2")["hits"]), 2)

    def test_a_refused_limit_is_still_refused(self):
        with self.assertRaises(RetrieverFailure):
            self.retrieve(grouped=True, limit=0)

    def test_a_search_with_no_match_still_reports_absence(self):
        result = self.search(query="zzqqxx")
        self.assertEqual(result["hits"], [])
        self.assertEqual(result["absence"]["classification"], "absent-corpus")

    def test_the_backend_itself_keeps_every_section(self):
        found = self.retrieve(grouped=False)
        self.assertGreater(len(found.hits), len({hit.record["path"] for hit in found.hits}))
        self.assertTrue(all("more_in_document" not in hit.record for hit in found.hits))

    def test_the_confidence_block_describes_only_the_hits_returned(self):
        found = self.retrieve(grouped=True, limit=1)
        self.assertEqual(len(found.hits), 1)
        self.assertEqual(found.confidence["level"], found.hits[0].record["confidence"]["level"])

    def test_scores_and_versions_stay_parallel_to_the_hits(self):
        found = self.retrieve(grouped=True)
        every = self.retrieve(grouped=False)
        best = {}
        for hit in every.hits:
            best.setdefault(hit.record["path"], hit)
        self.assertEqual([(hit.locator, hit.score, hit.version_id) for hit in found.hits],
                         [(hit.locator, hit.score, hit.version_id) for hit in best.values()])


class MeasuredGain(unittest.TestCase):
    def test_collapsing_documents_finds_documents_a_crowded_top_ten_dropped(self):
        report = measured.report()
        self.assertLess(report["before"]["hit_at_10"], 1.0)
        self.assertEqual(report["after"]["hit_at_10"], 1.0)
        self.assertGreater(report["after"]["mrr"], report["before"]["mrr"])
        self.assertEqual(report["after"]["documents_repeated"], 0)
        self.assertGreater(report["before"]["documents_repeated"], 0)


if __name__ == "__main__":
    unittest.main()
