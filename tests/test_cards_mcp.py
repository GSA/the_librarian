"""The read-only match_cards tool over stdio MCP: matched, stale and no_match (Kata a199)."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.support import clone_release

TEXT = "# Guide\n\n## Overview\n\nZzunique widgets are retained for seven days.\n"
LOCATOR = "documents/guide.md#overview"
QUOTE = "widgets are retained for seven days"


def run(root, *args):
    done = subprocess.run([sys.executable, *args], cwd=root, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)
    assert done.returncode == 0, done.stderr
    return done.stdout


class MatchCards(unittest.IsolatedAsyncioTestCase):
    def kit(self, directory):
        root = Path(directory) / "kit"
        clone_release(root)
        (root / "documents").mkdir(exist_ok=True)
        (root / "documents/guide.md").write_text(TEXT)
        (root / "config/selection.json").write_text(json.dumps({
            "schema_version": 1, "audience": "authorized-local",
            "documents": [{"path": "documents/guide.md", "role": "toolkit-documentation", "context": []}],
            "context_rules": {}, "renditions": []}))
        run(root, "tools/initialize.py")
        run(root, "-m", "tools.context_index.context_index", "build")
        return root

    def card(self, root, request, *args):
        return json.loads(run(root, "-m", "tools.review_events.cards", "--root", str(root), *args,
                              "--actor", "operator-1", "--request-id", request))

    def parameters(self, root):
        return StdioServerParameters(
            command=sys.executable, args=["-m", "the_librarian_mcp.server", "--root", str(root)],
            env=dict(os.environ, PYTHONPATH=str(root / "tools/context-mcp/src")))

    async def test_match_cards_matches_then_reports_stale_and_never_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.kit(directory)
            [card_id] = self.card(root, "req-1", "propose", "--question", "How long are widgets retained?",
                                  "--answer", "Seven days.",
                                  "--claim", json.dumps({"locator": LOCATOR, "quote": QUOTE}))["entry_ids"]
            self.card(root, "req-2", "approve", card_id, "--reason", "Checked.")
            async with stdio_client(self.parameters(root)) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = {t.name: t for t in (await session.list_tools()).tools}
                    self.assertTrue(tools["match_cards"].annotations.read_only_hint)
                    found = await session.call_tool("match_cards", {"question": "how long are widgets retained"})
                    self.assertFalse(found.is_error, found)
                    payload = json.loads(found.content[0].text)
                    self.assertEqual((payload["status"], payload["matches"][0]["answer"]), ("matched", "Seven days."))
                    other = json.loads((await session.call_tool("match_cards", {
                        "question": "what is the escalation path"})).content[0].text)
                    self.assertEqual((other["status"], other["matches"], other["stale"]), ("no_match", [], []))
                    for bad in ({"question": ""}, {"question": "ok words", "limit": 0},
                                {"question": "ok words", "limit": 11}):
                        with self.subTest(bad=bad):
                            self.assertTrue((await session.call_tool("match_cards", bad)).is_error)
                    searched = json.loads((await session.call_tool("search", {"query": "Seven days"})).content[0].text)
                    self.assertEqual([h for h in searched["hits"] if "Seven days." in json.dumps(h)], [])
            (root / "documents/guide.md").write_text(TEXT.replace("seven", "ten"))
            run(root, "-m", "tools.context_index.context_index", "build")
            async with stdio_client(self.parameters(root)) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    stale = json.loads((await session.call_tool("match_cards", {
                        "question": "how long are widgets retained"})).content[0].text)
                    self.assertEqual((stale["status"], stale["matches"]), ("no_match", []))
                    self.assertEqual([r["code"] for r in stale["stale"][0]["reasons"]],
                                     ["source-changed", "quote-not-found"])
                    self.assertNotIn("Seven days.", json.dumps(stale["stale"]))


if __name__ == "__main__":
    unittest.main()
