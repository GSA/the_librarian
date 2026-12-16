"""Readers serve the last published index as a snapshot; new documents are pending (Kata zdda)."""
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import unittest

from tools.context_index import context_index as index
from tests.support import WorkspaceCase

DOCS = {"documents/a.md": "# Alpha\n\nalphaword is here.\n", "documents/b.md": "# Beta\n\nbetaword is here.\n"}


class SnapshotCase(WorkspaceCase):
    def setUp(self):
        super().setUp()
        (self.root / "documents").mkdir()
        for name, text in DOCS.items():
            (self.root / name).write_text(text)
        self.config["documents"] = [{"path": n, "role": "doc", "context": []} for n in DOCS]
        self.build()

    def select(self, name, text):
        (self.root / name).write_text(text)
        self.config["documents"].append({"path": name, "role": "doc", "context": []})
        self.save_config()

    def cli(self, *operation):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = index.main(["--root", str(self.root), "--manifest", str(self.manifest),
                               "--db", str(self.db), *operation])
        return code, out.getvalue(), err.getvalue()

    def strict(self):
        config, checksum = index.load_manifest(self.manifest, self.root)
        with closing(index.readonly(self.db)) as db:
            return index.freshness(db, self.root, self.manifest, self.db, config, checksum, reuse=True)


class PendingDocuments(SnapshotCase):
    def test_a_new_selected_document_is_pending_and_the_snapshot_still_answers(self):
        self.select("documents/c.md", "# Gamma\n\ngammaword is here.\n")
        for operation in (("search", "alphaword"), ("get", "documents/a.md"),
                          ("get-many", "documents/a.md", "documents/b.md"), ("outline", "documents/a.md")):
            code, out, err = self.cli(*operation)
            self.assertEqual((code, err), (0, ""), operation)
            result = json.loads(out)
            self.assertEqual((result["pending_documents"], result["pending_paths"]), (1, ["documents/c.md"]))
            self.assertRegex(result["index_published_at"], r"^\d{4}-\d\d-\d\dT")
        self.assertEqual(len(json.loads(self.cli("search", "alphaword")[1])["hits"]), 1)

    def test_pending_text_is_not_served_and_reading_it_names_the_missing_locator(self):
        self.select("documents/c.md", "# Gamma\n\ngammaword is here.\n")
        self.assertEqual(json.loads(self.cli("search", "gammaword")[1])["hits"], [])
        code, _, err = self.cli("get", "documents/c.md")
        self.assertEqual(code, 1)
        self.assertIn("Locator not indexed", err)

    def test_status_reports_pending_documents_and_stays_fresh(self):
        self.select("documents/c.md", "# Gamma\n\ngammaword is here.\n")
        status = json.loads(self.cli("status")[1])
        self.assertTrue(status["fresh"])
        self.assertEqual((status["pending_documents"], status["pending_paths"]), (1, ["documents/c.md"]))

    def test_pending_paths_are_capped_at_twenty(self):
        for number in range(25):
            self.select(f"documents/n{number:02d}.md", f"# N{number}\n\nword{number}\n")
        result = json.loads(self.cli("search", "alphaword")[1])
        self.assertEqual((result["pending_documents"], len(result["pending_paths"])), (25, 20))

    def test_publication_and_the_strict_check_still_refuse_pending_documents(self):
        self.select("documents/c.md", "# Gamma\n\ngammaword is here.\n")
        self.assertIn("manifest document set changed", self.strict())
        self.assertEqual(json.loads(self.cli("status")[1])["pending_documents"], 1)
        self.build()
        self.assertEqual(self.strict(), [])
        result = json.loads(self.cli("search", "gammaword")[1])
        self.assertEqual((len(result["hits"]), result["pending_documents"]), (1, 0))


class ChangedDocuments(SnapshotCase):
    def change(self, name="documents/a.md"):
        (self.root / name).write_text(DOCS[name] + "\nEdited after publication.\n")

    def test_a_changed_document_is_stale_alone_and_the_rest_stays_readable(self):
        self.change()
        code, out, err = self.cli("get", "documents/a.md")
        self.assertEqual((code, err), (0, ""))
        stale = json.loads(out)
        self.assertEqual((stale["status"], stale["path"]), ("stale", "documents/a.md"))
        self.assertNotIn("pieces", stale)
        self.assertEqual(json.loads(self.cli("get", "documents/b.md")[1]).get("status"), None)
        found = json.loads(self.cli("search", "alphaword")[1])
        self.assertEqual(found["hits"], [])
        self.assertEqual(found["stale_paths"], [{"path": "documents/a.md", "reason": "source-changed"}])
        self.assertEqual(len(json.loads(self.cli("search", "betaword")[1])["hits"]), 1)

    def test_get_many_marks_only_the_changed_request_stale(self):
        self.change()
        result = json.loads(self.cli("get-many", "documents/a.md", "documents/b.md")[1])
        self.assertEqual([r.get("status") for r in result["requests"]], ["stale", None])

    def test_a_document_that_disappears_is_stale_alone(self):
        (self.root / "documents/a.md").unlink()
        self.assertEqual(json.loads(self.cli("get", "documents/a.md")[1])["status"], "stale")
        self.assertEqual(json.loads(self.cli("status")[1])["stale_documents"], 1)

    def test_searching_inside_a_stale_document_is_refused_not_reported_absent(self):
        self.change()
        code, _, err = self.cli("search", "alphaword", "--path", "documents/a.md")
        self.assertEqual(code, 1)
        self.assertIn("stale", err)


class WholeIndexRefusals(SnapshotCase):
    def test_a_document_no_longer_selected_refuses_every_read(self):
        self.config["documents"] = self.config["documents"][:1]
        self.save_config()
        for operation in (("search", "alphaword"), ("get", "documents/a.md")):
            code, _, err = self.cli(*operation)
            self.assertEqual(code, 1)
            self.assertIn("Index is stale", err)
            self.assertIn("no longer selected: documents/b.md", err)

    def test_a_policy_change_refuses_every_read_even_with_pending_documents(self):
        self.select("documents/c.md", "# Gamma\n\ngammaword is here.\n")
        (self.root / "config/policy.local.json").write_text(json.dumps({"excluded_name_patterns": ["zzz"]}))
        code, _, err = self.cli("search", "alphaword")
        self.assertEqual(code, 1)
        self.assertIn("metadata changed: policy_hash", err)

    def test_a_missing_pin_table_is_a_whole_index_refusal(self):
        import sqlite3
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("DROP TABLE document_pins")
        self.assertIn("pin schema missing; run build", self.strict())
        self.assertEqual(self.cli("status")[0], 1)


if __name__ == "__main__":
    unittest.main()
