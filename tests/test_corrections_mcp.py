"""The always-listed, read-only ``corrections`` MCP lookup, over stdio."""

import json
import subprocess
import sys
import tempfile
import unittest

from mcp import ClientSession
from mcp.client.stdio import stdio_client

from tests import test_learnings_mcp as learning_tests
from tests.support import READ_TOOLS

LOCATOR = "documents/guide.md#overview"
CLAIM = "zzuniquesubject material."


class CorrectionsTool(unittest.IsolatedAsyncioTestCase):
    kit = learning_tests.LearningTools.kit
    parameters = learning_tests.LearningTools.parameters

    def cli(self, root, *args):
        done = subprocess.run([sys.executable, "-m", "tools.review_events.corrections", "--root", str(root), *args],
                              capture_output=True, text=True, cwd=root)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def record(self, root):
        self.cli(root, "init")
        state = self.cli(root, "status")["state_token"]
        self.cli(root, "record", "--kind", "dispute", "--locator", LOCATOR, "--claim", CLAIM,
                 "--summary", "A newer answer disagrees.", "--source-type", "question",
                 "--question", "Is it so?", "--answer", "No.", "--answered-by", "owner",
                 "--answered-on", "2026-01-02", "--actor", "operator:test", "--request-id", "req-c1",
                 "--expected-state", state)

    async def test_the_lookup_is_listed_read_only_and_shows_the_recorded_correction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.kit(directory)
            self.record(root)
            async with stdio_client(self.parameters(root)) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = {t.name: t for t in (await session.list_tools()).tools}
                    self.assertEqual(set(tools), READ_TOOLS)
                    self.assertTrue(tools["corrections"].annotations.read_only_hint)
                    response = await session.call_tool("corrections", {"status": "open"})
                    self.assertFalse(response.is_error, response)
                    found = json.loads(response.content[0].text)
                    [row] = found["records"]
                    self.assertEqual((row["status"], row["attribution"]["who"], row["attribution"]["origin"]),
                                     ("open", "operator:test", "claim-correction"))
                    self.assertIn("index_published_at", found)
                    empty = json.loads((await session.call_tool("corrections", {"status": "resolved"})).content[0].text)
                    self.assertEqual(empty["records"], [])
                    refused = await session.call_tool("corrections", {"max_output_chars": 100})
                    self.assertTrue(refused.is_error)


if __name__ == "__main__":
    unittest.main()
