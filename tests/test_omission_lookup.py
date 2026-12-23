"""Kata e3ja: the body-free omission record and the read-only lookup, on synthetic fixtures."""
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests import test_mcp
from tests.support import clone_release, seeded_instance
from tests.test_intake_exclusions import ExcludedCase, MANIFEST, RULES, exclusions
from tools.intake import cohort, cohort_ingest, deselect, omissions, store
from tools.intake.contracts import IntakeError

SECRET = "synthetic-secret-body"


def reject_transport(token):
    """Accepts every rendition except those whose review prompt holds ``token``."""
    return test_mcp.MCPSupersession._transport(reject_token=token)


class OmissionCase(ExcludedCase):
    """Excluded, refused, rejected, duplicate and healthy files in one cohort."""

    def setUp(self):
        super().setUp()
        self.writable()
        for name, raw in {"reject-me.md": ("# Reject\n%s\n" % SECRET).encode(),
                          "copy-a.md": b"# Same\nIdentical duplicate text\n",
                          "docs/copy-b.md": b"# Same\nIdentical duplicate text\n"}.items():
            (self.inbox / name).parent.mkdir(parents=True, exist_ok=True)
            (self.inbox / name).write_bytes(raw)
        self.transport = reject_transport(SECRET)
        self.report = self.qualify()
        self.index_db = self.root / cohort.DEFAULT_INDEX

    def rows(self):
        with store.locked(self.root) as c:
            return {r["path"]: dict(r) for r in c.execute("SELECT * FROM omissions")}

    def ask(self, **query):
        return omissions.lookup(self.root, renditions=self.selected(), **query)

    def one(self, **query):
        found = self.ask(**query)
        self.assertEqual(len(found["matches"]), 1, found)
        return found["matches"][0]


class RecordTests(OmissionCase):
    def test_each_omission_class_gets_a_body_free_disposition_and_reason(self):
        rows = {path: (r["disposition"], r["reason"]) for path, r in self.rows().items()}
        expected = {
            "cache/x.pom": ("excluded", "maven-cache"),
            "web/node_modules/pkg/readme.md": ("excluded", "node-modules"),
            "repo/.svn/pristine/ab/copy.md": ("excluded", "svn"),
            "scan.pdf": ("needs-runtime", "runtime-not-provisioned"),
            "a/broken.doc": ("needs-reader", None), "word.docx": ("needs-reader", None),
            "bad.txt": ("unreadable", None), "empty.md": ("empty", None),
            "site/spud-out/site/assets/app.js": ("skipped-asset", None),
            "a/SAMPLE+\u2014+Review Checklist.doc:Zone.Identifier": ("skipped-artifact", None),
            "link.md": ("unsafe-path", None),
            "reject-me.md": ("rejected", "standing-rejected-reviewer-rejected")}
        for path, found in expected.items():
            self.assertEqual(rows.get(path, ("missing",))[0], found[0], path)
        self.assertEqual({p: rows[p] for p in ("cache/x.pom", "reject-me.md")},
                         {p: expected[p] for p in ("cache/x.pom", "reject-me.md")})
        self.assertEqual(rows["scan.pdf"][0], "needs-runtime")
        # Healthy, selected documents leave no row.
        self.assertNotIn("a/notes.md", rows)
        self.assertNotIn(SECRET, json.dumps(rows))
        with store.locked(self.root) as c:
            columns = [r[1] for r in c.execute("PRAGMA table_info(omissions)")]
        self.assertEqual(columns, ["system", "path", "disposition", "reason", "receipt_id", "seen", "last_run"])

    def test_a_replayed_unchanged_inbox_writes_no_row(self):
        before = self.rows()
        self.qualify()
        self.assertEqual(self.rows(), before)

    def test_a_fixed_file_loses_its_row_and_a_new_refusal_gains_one(self):
        self.writable()
        (self.inbox / "empty.md").write_bytes(b"# Now filled\nSynthetic text\n")
        (self.inbox / "another.docx").write_bytes(b"PK\x03\x04")
        self.qualify()
        rows = self.rows()
        self.assertNotIn("empty.md", rows)
        self.assertEqual(rows["another.docx"]["disposition"], "needs-reader")

    def test_deselect_records_rule_and_duplicate_reasons_for_mapped_paths(self):
        self.rules_path.unlink()
        self.qualify()  # without rules the excluded classes are selected
        self.rules_path.write_text(json.dumps(RULES))
        rules = exclusions.discover(self.root)
        deselect.deselect(self.root, MANIFEST, rules=rules, rule_ids=["maven-cache"], dedupe=True,
                          actor="operator", apply=True)
        rows = self.rows()
        self.assertEqual((rows["cache/x.pom"]["disposition"], rows["cache/x.pom"]["reason"]),
                         ("deselected", "rule:maven-cache"))
        duplicate = [r for r in rows.values() if (r["reason"] or "").startswith("duplicate-of:")]
        self.assertEqual(len(duplicate), 1)
        self.assertRegex(duplicate[0]["reason"], r"\Aduplicate-of:D\d+\Z")
        # A later qualify does not overwrite the operator's removal with a different reason.
        self.qualify()
        self.assertEqual(self.rows()["cache/x.pom"]["disposition"], "excluded")  # rules now exclude it again

    def test_partial_walks_never_mark_unwalked_paths_missing(self):
        omissions_before = self.rows()
        with store.locked(self.root) as c, c:
            omissions.record_run(c, "inbox", [], complete=False)
        self.assertEqual(self.rows(), omissions_before)

    def test_an_old_ledger_without_the_table_gains_it_from_the_next_writer(self):
        with contextlib.closing(sqlite3.connect(store.locations(self.root)[2])) as c, c:
            c.execute("DROP TABLE omissions")
        self.assertEqual(self.ask(path="scan.pdf")["status"], "unavailable")  # the reader never writes
        with store.locked(self.root) as c:
            self.assertEqual(omissions.counts(c), {})
        self.assertEqual(store.audit(self.root)["audited"], True)


class LookupTests(OmissionCase):
    def test_path_answers_per_class(self):
        cases = {"cache/x.pom": ("excluded", "maven-cache"), "scan.pdf": ("needs-runtime", None),
                 "a/broken.doc": ("needs-reader", None), "empty.md": ("empty", None),
                 "bad.txt": ("unreadable", None), "link.md": ("unsafe-path", None),
                 "reject-me.md": ("rejected", None)}
        for path, (disposition, reason) in cases.items():
            match = self.one(path=path)
            self.assertEqual((match["status"], match["disposition"]), ("not-indexed", disposition), path)
            if reason:
                self.assertEqual(match["reason"], reason)
            self.assertEqual(match["inbox_file"], "present")

    def test_a_selected_path_and_its_receipt_are_indexed(self):
        entry = self.entry(self.report, "a/notes.md")
        self.assertEqual(self.one(path="a/notes.md")["status"], "indexed")
        self.assertEqual(self.one(receipt=entry["receipt_id"])["status"], "indexed")

    def test_unknown_is_distinct_from_not_indexed(self):
        for query in ({"path": "never/seen.md"}, {"receipt": "D9999"}):
            found = self.ask(**query)
            self.assertEqual((found["status"], found["matches"]), ("unknown", [{"status": "unknown"}]))
            self.assertIn("unknown means", found["notice"])
        self.assertNotEqual(self.ask(path="scan.pdf")["status"], "unknown")

    def test_a_receipt_with_a_reason_is_found_by_receipt(self):
        receipt = self.entry(self.report, "reject-me.md")["receipt_id"]
        match = self.one(receipt=receipt)
        self.assertEqual((match["status"], match["disposition"]), ("not-indexed", "rejected"))

    def test_a_file_that_left_the_inbox_is_reported_missing_not_unknown(self):
        self.writable()
        (self.inbox / "cache/x.pom").unlink()
        (self.inbox / "scan.pdf").unlink()
        (self.inbox / "a/notes.md").unlink()
        self.qualify()
        for path in ("cache/x.pom", "scan.pdf"):
            match = self.one(path=path)
            self.assertEqual((match["status"], match["inbox_file"]), ("not-indexed", "missing"), path)
        gone = self.one(path="a/notes.md")
        self.assertEqual(gone["inbox_file"], "missing")
        self.assertIn(gone["status"], {"not-indexed", "indexed"})
        # Moved: the new name is a new path, the old one is reported missing.
        self.assertEqual(self.ask(path="moved/x.pom")["status"], "unknown")

    def test_default_scope_hides_system_receipt_state_and_unselected_duplicate_targets(self):
        match = self.one(path="cache/x.pom")
        self.assertEqual(set(match), {"status", "disposition", "reason", "inbox_file"})
        with store.locked(self.root) as c, c:
            c.execute("UPDATE omissions SET reason='duplicate-of:D777' WHERE path='cache/x.pom'")
        self.assertEqual(self.one(path="cache/x.pom")["reason"], "duplicate-of")
        wide = omissions.lookup(self.root, renditions=self.selected(), path="cache/x.pom", expose=True)
        match = wide["matches"][0]
        self.assertEqual(match["reason"], "duplicate-of:D777")
        self.assertEqual((match["system"], match["ledger_state"]), ("inbox", "received"))
        self.assertEqual(wide["scope"], "whole-ledger")

    def test_the_receipt_of_an_unselected_document_is_not_revealed_by_default(self):
        received = self.entry(self.report, "cache/x.pom")["receipt_id"]
        match = self.one(path="cache/x.pom")
        self.assertNotIn(received, json.dumps(self.ask(path="cache/x.pom")))
        self.assertNotIn("system", match)

    def test_an_unselected_document_with_no_omission_row_hides_its_ledger_state_by_default(self):
        with store.locked(self.root) as c, c:
            c.execute("DELETE FROM omissions WHERE path='reject-me.md'")
        match = self.one(path="reject-me.md")
        self.assertEqual((match["disposition"], match["reason"]), ("not-selected", "ingested-not-selected"))
        self.assertNotRegex(json.dumps(match), r"extracted|received|ledger")
        wide = omissions.lookup(self.root, renditions=self.selected(), path="reject-me.md", expose=True)
        self.assertEqual(wide["matches"][0]["ledger_state"], "extracted")

    def test_without_the_docs_table_a_healthy_path_still_resolves_to_its_receipt(self):
        with contextlib.closing(sqlite3.connect(store.locations(self.root)[2])) as c, c:
            c.execute("DROP TABLE docs")
        self.assertEqual(self.ask(path="a/notes.md")["status"], "unknown")  # before the next run
        self.qualify()
        self.assertEqual(self.one(path="a/notes.md")["status"], "indexed")
        self.assertEqual(self.one(path="cache/x.pom")["disposition"], "excluded")
        self.assertEqual(self.ask(path="never/seen.md")["status"], "unknown")
        self.writable()
        (self.inbox / "a/notes.md").unlink()
        self.qualify()
        self.assertEqual(self.one(path="a/notes.md")["inbox_file"], "missing")

    def test_invalid_queries_are_refused(self):
        for query in ({}, {"path": "a", "receipt": "D1"}, {"receipt": "x"}, {"path": ""},
                      {"path": "a", "system": ""}):
            with self.subTest(query=query), self.assertRaises(IntakeError):
                self.ask(**query)

    def test_lookup_writes_nothing_and_is_body_free(self):
        before = self.rows()
        for path in ("cache/x.pom", "reject-me.md", "scan.pdf"):
            self.assertNotIn(SECRET, json.dumps(self.ask(path=path)))
        self.assertEqual(self.rows(), before)

    def test_audit_recomputes_classification_rows_from_a_fresh_classify(self):
        entries = cohort_ingest.classify(self.root, self.inbox, exclusions=exclusions.discover(self.root))
        self.assertEqual(omissions.audit(self.root, entries, "inbox")["differences"], [])
        with store.locked(self.root) as c, c:
            c.execute("UPDATE omissions SET reason='wrong' WHERE path='cache/x.pom'")
            c.execute("DELETE FROM omissions WHERE path='scan.pdf'")
            c.execute("INSERT INTO omissions VALUES('inbox','ghost.bin','empty',NULL,NULL,1,0)")
        found = {d["path"]: d["kind"] for d in omissions.audit(self.root, entries, "inbox")["differences"]}
        self.assertEqual(found, {"cache/x.pom": "differing", "scan.pdf": "missing", "ghost.bin": "extra"})


class CommandTests(OmissionCase):
    def test_status_and_audit_commands_are_body_free_and_read_only(self):
        import io
        before = self.rows()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cohort.main(["omissions-status", "--root", str(self.root)]), 0)
            self.assertEqual(cohort.main(["audit-omissions", "--root", str(self.root), "--inbox", str(self.inbox),
                                          "--system", "inbox"]), 0)
        status, audited = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertGreaterEqual(status["omissions"]["excluded"], 3)
        self.assertEqual(audited["differences"], [])
        self.assertNotIn(SECRET, out.getvalue())
        self.assertEqual(self.rows(), before)


class McpOmissionTools(unittest.IsolatedAsyncioTestCase):
    """The MCP tool answers inside the published selection and withholds unselected detail by default."""

    @classmethod
    def setUpClass(cls):
        """The cohort is qualified and indexed once; each test gets its own writable copy (tests/support.py)."""
        cls.fresh = staticmethod(seeded_instance(cls, cls.seed))

    @classmethod
    def seed(cls, base):
        root, inbox = base / "kit", base / "inbox"
        clone_release(root)
        subprocess.run([sys.executable, str(root / "tools/initialize.py"), "--root", str(root)],
                       capture_output=True, text=True, check=True)
        store.initialize(root)
        (root / "documents").mkdir(exist_ok=True)
        (root / "documents/context.md").write_text("# Context\n\nMaintained cohort context.\n")
        inbox.mkdir()
        (inbox / "kept.md").write_text("# kept\n\nSynthetic kept text.\n")
        (inbox / "rejected.md").write_text("# rejected\n\n%s\n" % SECRET)
        (inbox / "empty.md").write_bytes(b"")
        (inbox / "legacy.docx").write_bytes(b"PK\x03\x04")
        (inbox / "node_modules").mkdir()
        (inbox / "node_modules/dep.md").write_text("# dep\n\nSynthetic dependency text.\n")
        (root / "config/intake-exclusions.local.json").write_text(json.dumps(
            {"version": 1, "rules": [{"id": "node-modules", "globs": ["**/node_modules/**"]}]}))
        test_mcp.MCPSupersession._seal(inbox)
        cls.addClassCleanup(test_mcp.MCPSupersession._writable, inbox)
        report = cohort.qualify(
            root, inbox, system="collector", actor="cohort-runner",
            policy_path="config/standing-policy.local.json", manifest="config/selection.local.json",
            model="gpt-5.6-terra", transport=reject_transport(SECRET), context=["documents/context.md"],
            exclusions=exclusions.discover(root))
        cls.receipt = {e["relative"]: e.get("receipt_id") for e in report["entries"]}
        subprocess.run([sys.executable, "-B", "-m", "tools.context_index.cli", "--root", str(root),
                        "--manifest", "config/selection.local.json", "build"],
                       cwd=root, capture_output=True, text=True, check=True)

    def setUp(self):
        base = self.fresh(self)
        self.addCleanup(test_mcp.MCPSupersession._writable, base / "inbox")
        self.root = base / "kit"

    def session(self, *extra):
        return stdio_client(StdioServerParameters(
            command=sys.executable,
            args=["-m", "the_librarian_mcp.server", "--root", str(self.root), *extra],
            env=dict(os.environ, PYTHONPATH=str(self.root / "tools/context-mcp/src"))))

    async def call(self, session, arguments, *, error=False):
        response = await session.call_tool("omission", arguments)
        self.assertEqual(response.is_error, error, response)
        text = response.content[0].text
        return text if error else json.loads(text)

    async def test_one_answer_per_omission_class_without_unselected_detail(self):
        async with self.session() as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = {t.name: t for t in (await session.list_tools()).tools}
            self.assertTrue(tools["omission"].annotations.read_only_hint)
            self.assertIn("unknown", tools["omission"].description)
            expected = {"empty.md": "empty", "legacy.docx": "needs-reader", "rejected.md": "rejected",
                        "node_modules/dep.md": "excluded"}
            for path, disposition in expected.items():
                found = await self.call(session, {"path": path})
                match = found["matches"][0]
                self.assertEqual((found["status"], match["disposition"]), ("not-indexed", disposition), path)
                self.assertEqual(found["scope"], "published-selection")
                self.assertNotIn("system", match)
            self.assertEqual((await self.call(session, {"path": "kept.md"}))["status"], "indexed")
            self.assertEqual((await self.call(session, {"path": "nothing/here.md"}))["status"], "unknown")
            unselected = await self.call(session, {"receipt": self.receipt["rejected.md"]})
            self.assertEqual(unselected["matches"][0]["disposition"], "rejected")
            self.assertNotIn(self.receipt["rejected.md"], json.dumps(unselected["matches"]))
            text = await self.call(session, {}, error=True)
            self.assertIn("exactly one", text)
            text = await self.call(session, {"receipt": "bogus"}, error=True)
            self.assertIn("omission_query_invalid", text)

    async def test_expose_catalog_adds_system_receipt_and_marks_the_path_untrusted(self):
        async with self.session("--expose-catalog") as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            found = await self.call(session, {"receipt": self.receipt["rejected.md"]})
            match = found["matches"][0]
            self.assertEqual((found["scope"], match["system"], match["receipt_id"]),
                             ("whole-ledger", "collector", self.receipt["rejected.md"]))
            self.assertEqual(match["path"], {"untrusted_text": "rejected.md"})

    async def test_a_stale_index_refuses_the_lookup(self):
        (self.root / "config/policy.local.json").write_text(json.dumps({"excluded_name_patterns": ["zzz"]}))
        async with self.session() as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            self.assertIn("Index is stale", await self.call(session, {"path": "empty.md"}, error=True))

    async def test_a_pending_addition_does_not_refuse_the_lookup(self):
        manifest = self.root / "config/selection.local.json"
        selection = json.loads(manifest.read_text())
        (self.root / "documents/added.md").write_text("# Added\n\nPending synthetic text.\n")
        selection["documents"].append({"path": "documents/added.md", "role": "doc", "context": []})
        manifest.write_text(json.dumps(selection))
        async with self.session() as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            answer = await self.call(session, {"path": "empty.md"})
            self.assertEqual((answer["pending_documents"], answer["pending_paths"]), (1, ["documents/added.md"]))


if __name__ == "__main__":
    unittest.main()
