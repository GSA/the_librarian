"""The opt-in operator tools over stdio MCP: gating, attribution, audit and the full correction lifecycle."""

import json
from pathlib import Path
import tempfile
import unittest

from mcp import ClientSession
from mcp.client.stdio import stdio_client

from tests.support import CORRECTION_WRITE_TOOLS, READ_TOOLS, ROOT
from tests import test_learnings_mcp as learning_tests
from the_librarian_mcp.config import Config, parser
from tools.review_events import contradictions, corrections

OPERATOR_TOOLS = {"record_correction", "resolve_correction", "disposition_contradiction", "promote_contradiction"}
LOCATOR = "documents/guide.md#overview"
CLAIM = "zzuniquesubject material."
COMMIT = "service-a@" + "c" * 40 + ":src/handler.py#L40-L62"
SOURCE = {"kind": "code_commit", "ref": COMMIT, "observed_at": "2026-11-02T12:00:00Z",
          "observed_behavior": "The handler differs."}
COMMIT_SOURCE = {"type": "code_commit", "locator": COMMIT}
ARGS = ("--operator-writes", "--operator-actor", "ops", "--audit-log", "--agent-label", "ops")


class OperatorConfig(unittest.TestCase):
    def build(self, *argv):
        return Config(**vars(parser("test").parse_args(["--root", str(ROOT), *argv])))

    def test_operator_writes_are_off_by_default_and_need_an_actor_and_an_audit_log(self):
        self.assertFalse(self.build().operator_writes)
        config = self.build(*ARGS)
        self.assertEqual((config.operator_writes, config.operator_identity), (True, "operator:ops"))
        with self.assertRaisesRegex(ValueError, "requires --operator-actor"):
            self.build("--operator-writes", "--audit-log", "--agent-label", "ops")
        with self.assertRaisesRegex(ValueError, "requires --audit-log"):
            self.build("--operator-writes", "--operator-actor", "ops")
        with self.assertRaisesRegex(ValueError, "only names the actor"):
            self.build("--operator-actor", "ops")
        with self.assertRaisesRegex(ValueError, "max-output-chars"):
            self.build(*ARGS, "--max-output-chars", "59999")

    def test_agent_correction_writes_do_not_enable_operator_tools(self):
        config = self.build("--correction-writes", "--agent-label", "pi")
        self.assertEqual((config.correction_writes, config.operator_writes), (True, False))


class OperatorTools(unittest.IsolatedAsyncioTestCase):
    parameters = learning_tests.LearningTools.parameters

    def kit(self, directory):
        root = learning_tests.LearningTools.kit(self, directory)
        corrections.initialize(root)  # the claim-correction store is an operator's explicit init, never created by a tool
        return root

    async def call(self, session, tool, arguments, ok=True):
        response = await session.call_tool(tool, arguments)
        self.assertEqual(response.is_error, not ok, response.content[0].text)
        return json.loads(response.content[0].text) if ok else response.content[0].text

    async def source_hash(self, session):
        return (await self.call(session, "get", {"locator": LOCATOR}))["pieces"][0]["source_hash"]

    async def test_without_the_flag_no_operator_tool_is_listed_or_callable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.kit(directory)
            async with stdio_client(self.parameters(root, "--correction-writes", "--agent-label", "pi")) as (r, w):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    names = {t.name for t in (await session.list_tools()).tools}
                    self.assertEqual(names, READ_TOOLS | CORRECTION_WRITE_TOOLS)
                    await self.call(session, "record_correction", {}, ok=False)

    async def test_an_operator_records_resolves_and_disposes_under_its_own_attribution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.kit(directory)
            async with stdio_client(self.parameters(root, *ARGS)) as (r, w):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    tools = {t.name: t for t in (await session.list_tools()).tools}
                    self.assertEqual(set(tools), READ_TOOLS | OPERATOR_TOOLS)
                    self.assertTrue(all(tools[n].annotations.idempotent_hint for n in OPERATOR_TOOLS))
                    record = {"kind": "dispute", "locator": LOCATOR, "claim": CLAIM, "summary": "Code differs.",
                              "source": COMMIT_SOURCE, "request_id": "req-o1"}
                    made = await self.call(session, "record_correction", record)
                    [correction] = made["correction_ids"]
                    self.assertNotIn("Code differs", json.dumps(made))
                    self.assertTrue((await self.call(session, "record_correction", record))["idempotent"])
                    listed = await self.call(session, "corrections", {"status": "open"})
                    [row] = listed["records"]
                    self.assertEqual((row["record"]["actor"], row["record"]["source"]["type"]),
                                     ("operator:ops", "code_commit"))
                    await self.call(session, "resolve_correction", {
                        "correction_ids": [correction], "kind": "retract", "summary": "Settled.",
                        "request_id": "req-o2"})
                    self.assertEqual((await self.call(session, "corrections", {"status": "resolved"}))["count"], 1)
                    await self.call(session, "record_correction", {**record, "request_id": "req-o3",
                                                                   "kind": "correct", "source": {"type": "bogus"}},
                                    ok=False)

    async def test_an_operator_dispositions_and_promotes_an_agent_contradiction_to_a_pinned_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.kit(directory)
            async with stdio_client(self.parameters(root, "--correction-writes", "--agent-label", "pi")) as (r, w):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    hash_ = await self.source_hash(session)
                    for number in (1, 2):
                        await self.call(session, "propose_correction", {
                            "locator": LOCATOR, "claim": CLAIM, "source_hash": hash_, "source": {
                                **SOURCE, "ref": COMMIT.replace("c" * 40, str(number) * 40)},
                            "authority_relation": "supersedes-stale-doc", "request_id": f"req-a{number}"})
            first, second = (r["contradiction_id"] for r in contradictions.read(root).contradictions)
            async with stdio_client(self.parameters(root, *ARGS)) as (r, w):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    routed = await self.call(session, "disposition_contradiction", {
                        "contradiction_id": first, "outcome": "routed", "routed_to": "kata-77",
                        "reason": "Owner to check.", "request_id": "req-o4"})
                    self.assertFalse(routed["idempotent"])
                    await self.call(session, "disposition_contradiction", {
                        "contradiction_id": first, "outcome": "retracted", "reason": "Mistaken.",
                        "request_id": "req-o5"})
                    promoted = await self.call(session, "promote_contradiction", {
                        "contradiction_id": second, "kind": "dispute", "summary": "Code keeps 90 days.",
                        "reason": "Checked the commit.", "request_id": "req-o6"})
                    again = await self.call(session, "promote_contradiction", {
                        "contradiction_id": second, "kind": "dispute", "summary": "Code keeps 90 days.",
                        "reason": "Checked the commit.", "request_id": "req-o6"})
                    self.assertEqual(again["correction_id"], promoted["correction_id"])
                    changed = await self.call(session, "promote_contradiction", {
                        "contradiction_id": second, "kind": "correct", "statement": "Ninety days.",
                        "summary": "Code keeps 90 days.", "reason": "Checked the commit.", "request_id": "req-o6"},
                        ok=False)
                    self.assertIn("different promotion", changed)
                    too_long = await session.call_tool("promote_contradiction", {
                        "contradiction_id": first, "kind": "dispute", "summary": "x" * 601,
                        "reason": "r", "request_id": "req-o7"})
                    self.assertTrue(too_long.is_error)
                    [row] = (await self.call(session, "corrections", {}))["records"]
                    self.assertEqual((row["record"]["source"]["type"], row["record"]["actor"]),
                                     ("code_commit", "operator:ops"))
                    active = await self.call(session, "contradictions", {"status": "all"})
                    self.assertEqual(sorted(c["disposition"] for c in active["contradictions"]),
                                     ["promoted", "retracted"])
            self.assertEqual(corrections.read(root).state["records"], 1)
            records = [json.loads(line) for line in
                       (root / ".local/audit/ops-mcp-access.jsonl").read_text().splitlines()]
            writes = [r["tool"] for r in records if r["tool"] in OPERATOR_TOOLS]
            self.assertEqual(writes, ["disposition_contradiction", "disposition_contradiction",
                                      "promote_contradiction", "promote_contradiction", "promote_contradiction",
                                      "promote_contradiction"])  # the last is the refused over-long summary


class OperatorTransport(unittest.TestCase):
    def test_http_refuses_operator_writes_without_authentication(self):
        import os, subprocess, sys
        with tempfile.TemporaryDirectory() as directory:
            root = Path(learning_tests.LearningTools.kit(None, directory, initialize=False))
            done = subprocess.run(
                [sys.executable, "-m", "the_librarian_mcp.server", "--root", str(root), *ARGS,
                 "--transport", "streamable-http", "--port", "0", "--insecure-no-auth"],
                env=dict(os.environ, PYTHONPATH=str(root / "tools/context-mcp/src")),
                capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("requires authentication", done.stderr)


if __name__ == "__main__":
    unittest.main()
