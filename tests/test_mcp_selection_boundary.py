"""The MCP catalog and review_events tools stay inside the published selection (Kata azg7)."""

import json
import os
import subprocess
import sys
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.support import clone_release, seeded_instance
from tests import test_mcp
from the_librarian_mcp.server import UNTRUSTED_NOTICE, mark_untrusted_events


class SelectionBoundary(unittest.IsolatedAsyncioTestCase):
    """One cohort: ``kept`` is selected; ``rejected`` was never selected; ``revoked`` was deselected."""

    @classmethod
    def setUpClass(cls):
        """The cohort is qualified and indexed once; each test gets its own writable copy (tests/support.py)."""
        cls.fresh = staticmethod(seeded_instance(cls, cls.seed))

    @classmethod
    def seed(cls, base):
        from tools.intake import cohort, deselect, store
        root, inbox = base / "kit", base / "inbox"
        clone_release(root)
        subprocess.run([sys.executable, str(root / "tools/initialize.py"), "--root", str(root)],
                       capture_output=True, text=True, check=True)
        store.initialize(root)
        (root / "documents").mkdir(exist_ok=True)
        (root / "documents/context.md").write_text("# Context\n\nMaintained cohort context.\n")
        inbox.mkdir()
        for name in ("kept", "rejected", "revoked"):
            (inbox / f"{name}.md").write_text(f"# {name}\n\nsecret-{name}-body.\n")
        test_mcp.MCPSupersession._seal(inbox)
        cls.addClassCleanup(test_mcp.MCPSupersession._writable, inbox)
        report = cohort.qualify(
            root, inbox, system="collector", actor="cohort-runner",
            policy_path="config/standing-policy.local.json", manifest="config/selection.local.json",
            model="gpt-5.6-terra", transport=test_mcp.MCPSupersession._transport(reject_token="secret-rejected-body"),
            context=["documents/context.md"])
        cls.receipt = {e["relative"].removesuffix(".md"): e["receipt_id"] for e in report["entries"]}
        assert {e["relative"]: e["qualification"] for e in report["entries"]} == {
            "kept.md": "qualified", "rejected.md": "rejected", "revoked.md": "qualified"}
        deselect.deselect(root, manifest="config/selection.local.json",
                          receipts=[cls.receipt["revoked"]], actor="operator", reason="Revoke.", apply=True)
        subprocess.run([sys.executable, "-B", "-m", "tools.context_index.cli", "--root", str(root),
                        "--manifest", "config/selection.local.json", "build"],
                       cwd=root, capture_output=True, text=True, check=True)

    def setUp(self):
        base = self.fresh(self)
        self.addCleanup(test_mcp.MCPSupersession._writable, base / "inbox")
        self.root = base / "kit"

    def session(self, *extra):
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "the_librarian_mcp.server", "--root", str(self.root), *extra],
            env=dict(os.environ, PYTHONPATH=str(self.root / "tools/context-mcp/src")))
        return stdio_client(parameters)

    async def call(self, session, tool, arguments=None, *, error=False):
        response = await session.call_tool(tool, arguments or {})
        self.assertEqual(response.is_error, error, response)
        text = response.content[0].text
        return text if error else json.loads(text)

    def ids(self, payload):
        return {record["id"] for record in payload["records"]}

    def event_receipts(self, payload):
        return {record["event"]["source"]["receipt_id"] for record in payload["records"]}

    async def test_catalog_returns_only_the_selected_receipt_and_what_it_owns(self):
        async with self.session() as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            page = await self.call(session, "catalog")
            receipts = {r["id"] for r in page["records"] if r["kind"] == "receipt"}
            self.assertEqual(receipts, {self.receipt["kept"]})
            self.assertEqual(page["total_matching"], page["count"])
            self.assertEqual(page["state"].keys(), {"state_token", "scope"})
            raw = json.dumps(page)
            for name in ("rejected", "revoked"):
                self.assertNotIn(self.receipt[name] + '"', raw)
                self.assertNotIn(name + ".md", raw)
            # Filters cannot widen the scope: an unselected receipt returns nothing.
            for name in ("rejected", "revoked"):
                scoped = await self.call(session, "catalog", {"receipt": self.receipt[name]})
                self.assertEqual((scoped["count"], scoped["total_matching"]), (0, 0), name)

    async def test_summary_counts_cover_only_the_selection(self):
        from tools.catalog import catalog_store
        whole = catalog_store.summarize_records(self.root)
        async with self.session() as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            summary = await self.call(session, "catalog", {"summary": True})
        self.assertLess(summary["total"], whole["total"])
        self.assertEqual(summary["by_kind"]["receipt"], 1)
        self.assertEqual(whole["by_kind"]["receipt"], 3)
        self.assertEqual(summary["state"].keys(), {"state_token", "scope"})

    async def test_review_events_exclude_unselected_receipts_and_count_only_selected(self):
        from tools.review_events import event_reader
        self.assertEqual({e["event"]["source"]["receipt_id"] for e in
                          event_reader.read_snapshot(self.root).query()["records"]},
                         {self.receipt["kept"], self.receipt["revoked"]})
        async with self.session() as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            page = await self.call(session, "review_events", {"scope": "extraction"})
            self.assertEqual(self.event_receipts(page), {self.receipt["kept"]})
            self.assertEqual(page["total_matching"], 1)
            self.assertEqual(page["state"].keys(), {"state_token", "scope"})
            self.assertNotIn(self.receipt["revoked"] + '"', json.dumps(page))
            for name in ("revoked", "rejected"):
                none = await self.call(session, "review_events", {"receipt": self.receipt[name]})
                self.assertEqual((none["count"], none["total_matching"]), (0, 0))

    async def test_event_text_is_marked_untrusted_and_the_stored_event_is_unchanged(self):
        from tools.review_events import event_reader
        stored = event_reader.read_snapshot(self.root).query(receipt_id=self.receipt["kept"])
        stored_event = stored["records"][0]["event"]
        async with self.session() as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            page = await self.call(session, "review_events", {"receipt": self.receipt["kept"]})
        event = page["records"][0]["event"]
        self.assertEqual(page["untrusted_text_notice"], UNTRUSTED_NOTICE)
        self.assertEqual([item["quote"] for item in event["evidence"]],
                         [{"untrusted_text": item["quote"]} for item in stored_event["evidence"]])
        self.assertEqual(event["reason"], {"untrusted_text": stored_event["reason"]})
        self.assertEqual(event["scope"]["description"], {"untrusted_text": stored_event["scope"]["description"]})
        self.assertEqual(event["event_id"], stored_event["event_id"])
        self.assertEqual(event["outcome"], stored_event["outcome"])

    def test_marking_wraps_every_free_text_field_and_leaves_structure(self):
        payload = {"records": [{"event": {
            "event_id": "rev-1", "outcome": "reviewed", "reason": "why", "correction_reason": None,
            "scope": {"description": "d", "content": ["text"]},
            "evidence": [{"kind": "agent_statement", "pointer": None, "quote": "q"}],
            "uncertainties": ["u"],
            "relationships": [{"kind": "duplicate_content", "scope": "s", "basis": "b"}]}}]}
        event = mark_untrusted_events(payload)["records"][0]["event"]
        self.assertEqual(event["reason"], {"untrusted_text": "why"})
        self.assertIsNone(event["correction_reason"])
        self.assertEqual(event["evidence"][0], {"kind": "agent_statement", "pointer": None,
                                                "quote": {"untrusted_text": "q"}})
        self.assertEqual(event["uncertainties"], [{"untrusted_text": "u"}])
        self.assertEqual(event["relationships"][0]["basis"], {"untrusted_text": "b"})
        self.assertEqual((event["event_id"], event["outcome"], event["scope"]["content"]),
                         ("rev-1", "reviewed", ["text"]))

    def change_policy(self):
        """A real whole-index change: the instance policy differs from the one the index was built under."""
        (self.root / "config/policy.local.json").write_text(json.dumps({"excluded_name_patterns": ["zzz"]}))

    async def test_a_stale_index_refuses_both_tools(self):
        self.change_policy()
        async with self.session() as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            for tool in ("catalog", "review_events"):
                arguments = {"scope": "extraction"} if tool == "review_events" else {}
                text = await self.call(session, tool, arguments, error=True)
                self.assertIn("Index is stale", text)
                self.assertNotIn(self.receipt["kept"], text)

    async def test_a_pending_addition_is_reported_and_the_published_selection_still_answers(self):
        manifest = self.root / "config/selection.local.json"
        selection = json.loads(manifest.read_text())
        (self.root / "documents/added.md").write_text("# Added\n\nPending synthetic text.\n")
        selection["documents"].append({"path": "documents/added.md", "role": "doc", "context": []})
        manifest.write_text(json.dumps(selection))
        async with self.session() as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            page = await self.call(session, "catalog")
            events = await self.call(session, "review_events", {"scope": "extraction"})
            self.assertEqual(self.ids(page) & {self.receipt["rejected"]}, set())
            self.assertIn(self.receipt["kept"], self.ids(page))
            self.assertEqual(self.event_receipts(events), {self.receipt["kept"]})
            for payload in (page, events):
                self.assertEqual(payload["pending_documents"], 1)
                self.assertEqual(payload["pending_paths"], ["documents/added.md"])

    async def test_expose_catalog_restores_whole_store_access_and_is_reported(self):
        async with self.session("--expose-catalog", "--audit-log", "--agent-label", "tester"
                                ) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            status = await self.call(session, "status")
            self.assertIs(status["expose_catalog"], True)
            page = await self.call(session, "catalog", {"limit": 25})
            self.assertEqual({r["id"] for r in page["records"] if r["kind"] == "receipt"},
                             set(self.receipt.values()))
            self.assertIn("records", page["state"])
            events = await self.call(session, "review_events", {"scope": "extraction"})
            self.assertEqual(self.event_receipts(events), {self.receipt["kept"], self.receipt["revoked"]})
            self.assertIn("untrusted_text", json.dumps(events))
        log = (self.root / ".local/audit/tester-mcp-access.jsonl").read_text().splitlines()
        self.assertTrue(log and all(json.loads(line)["expose_catalog"] is True for line in log))

    async def test_default_status_reports_the_boundary_and_audit_records_it(self):
        async with self.session("--audit-log", "--agent-label", "tester") as (read, write), \
                ClientSession(read, write) as session:
            await session.initialize()
            self.assertIs((await self.call(session, "status"))["expose_catalog"], False)
        log = (self.root / ".local/audit/tester-mcp-access.jsonl").read_text().splitlines()
        self.assertTrue(all(json.loads(line)["expose_catalog"] is False for line in log))


if __name__ == "__main__":
    unittest.main()
