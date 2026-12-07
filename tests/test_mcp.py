"""Exercise actual stdio MCP against an empty independent copy."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.support import clone_release
from the_librarian_mcp.config import TOOLKIT_FILES, Config, parser


class MCPConfig(unittest.TestCase):
    def test_paths_are_derived_from_the_toolkit_root(self):
        config = Config(root=ROOT)
        self.assertEqual(config.toolkit_root, ROOT)
        self.assertEqual(config.context_module, "tools.context_index.context_index")
        self.assertEqual(config.event_module, "tools.review_events.event_reader")
        self.assertEqual(config.diagnostics_path, ROOT / "tools/diagnostics/retrieval_log.py")
        self.assertLessEqual(TOOLKIT_FILES, set(json.loads((ROOT / "release-files.json").read_text())))

    def test_incomplete_clone_missing_new_dependencies_is_rejected(self):
        for missing in ("tools/context_index/cli.py", "tools/catalog/contracts.py",
                        "tools/schemas/corrections.sql", "tools/schemas/intake.sql"):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve() / "kit"
                clone_release(root)
                (root / missing).unlink()
                with self.assertRaisesRegex(ValueError, "complete trusted toolkit clone"):
                    Config(root=root)

    def test_required_toolkit_paths_cannot_use_symlinks(self):
        for linked in ("tools/__init__.py", "tools/context_index/context_index.py",
                       "tools/context_index", "tools/policy.py",
                       "tools/diagnostics/retrieval_log.py"):
            with self.subTest(linked=linked), tempfile.TemporaryDirectory() as directory:
                home = Path(directory).resolve()
                root = home / "kit"
                clone_release(root)
                target = root / linked
                outside = home / ("outside.py" if target.is_file() else "outside")
                if target.is_dir():
                    target.rename(outside)
                    target.symlink_to(outside, target_is_directory=True)
                else:
                    outside.write_bytes(target.read_bytes())
                    target.unlink()
                    target.symlink_to(outside)
                with self.assertRaisesRegex(ValueError, "complete trusted toolkit clone"):
                    Config(root=root)

    def test_malformed_release_manifest_is_rejected(self):
        for mutate in (
            lambda paths: {name: True for name in paths},
            lambda paths: [*paths, paths[0]],
            lambda paths: [name for name in paths if name != "tools/policy.py"],
            lambda paths: [name for name in paths
                           if name != "tools/diagnostics/retrieval_log.py"],
            lambda paths: [name for name in paths
                           if name != "tools/context_index/renditions.py"],
            lambda paths: [name for name in paths
                           if name != "tools/review_events/review-event-v1.schema.json"],
            lambda paths: [name for name in paths if name != "config/selection.json"],
            lambda paths: [name for name in paths
                           if name != "tools/schemas/export_schemas.py"],
        ):
            with self.subTest(mutate=mutate), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve() / "kit"
                clone_release(root)
                manifest = root / "release-files.json"
                manifest.write_text(json.dumps(mutate(json.loads(manifest.read_text()))))
                with self.assertRaisesRegex(ValueError, "complete trusted toolkit clone"):
                    Config(root=root)

    def test_other_root_cannot_shadow_trusted_modules(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "tools/context_index").mkdir(parents=True)
            (root / "tools/context_index/context_index.py").write_text("raise RuntimeError('shadow')")
            with self.assertRaisesRegex(ValueError, "complete trusted toolkit clone"):
                Config(root=root)

    def test_config_loads_in_a_clean_install_where_tools_is_not_importable(self):
        """An adopter's venv has only the adapter; the toolkit is reached by path, never via sys.path."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "kit"
            clone_release(root)
            elsewhere = Path(directory).resolve() / "elsewhere"
            elsewhere.mkdir()
            code = ("import sys\n"
                    "from pathlib import Path\n"
                    "from the_librarian_mcp.config import Config\n"
                    "assert not any(Path(p, 'tools', 'policy.py').exists() for p in sys.path if p), sys.path\n"
                    f"Config(root=Path({str(root)!r}))\n")
            result = subprocess.run([sys.executable, "-c", code], cwd=elsewhere, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_script_path_overrides_are_not_accepted(self):
        arguments = parser("test")
        for option in ("--reader", "--event-reader"):
            with self.subTest(option=option), self.assertRaises(SystemExit):
                arguments.parse_args(["--root", "/tmp", option, "/tmp/tool.py"])


class MCP(unittest.IsolatedAsyncioTestCase):
    async def test_empty_service(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "kit"
            clone_release(root)
            setup = subprocess.run([sys.executable, str(root / "tools/initialize.py")],
                                   capture_output=True, text=True)
            self.assertEqual(setup.returncode, 0, setup.stderr)
            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-m", "the_librarian_mcp.server", "--root", str(root),],
                env=dict(os.environ, PYTHONPATH=str(root / "tools/context-mcp/src")),
            )
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    self.assertEqual({t.name for t in tools.tools},
                                     {"status", "search", "get", "get_many", "catalog", "review_events", "learnings"})
                    for tool, arguments in (
                        ("status", {}), ("search", {"query": "documentation"}),
                        ("catalog", {}), ("review_events", {"scope": "documentation"}), ("learnings", {}),
                    ):
                        response = await session.call_tool(tool, arguments)
                        self.assertFalse(response.is_error, response)
                        payload = json.loads(response.content[0].text)
                        if tool == "status":
                            self.assertEqual(payload["documents"], 0)
                        elif tool == "search":
                            self.assertEqual(payload["hits"], [])
                        else:
                            self.assertEqual(payload["count"], 0)
                    response = await session.call_tool("record_learning", {
                        "kind": "finding", "summary": "x", "basis": "observed", "request_id": "req-1"})
                    self.assertTrue(response.is_error)  # writes are opt-in
                    response = await session.call_tool("catalog", {"summary": True})
                    self.assertFalse(response.is_error, response)
                    summary = json.loads(response.content[0].text)
                    self.assertEqual((summary["total"], summary["by_kind"]), (summary["state"]["records"], summary["by_kind"]))
                    self.assertEqual(summary["artifacts"]["coverage"], {})
                    response = await session.call_tool("catalog", {"summary": True, "kind": "source"})
                    self.assertTrue(response.is_error)
                    response = await session.call_tool("get", {"locator": "documents/missing.md"})
                    self.assertTrue(response.is_error)

    def test_stale_status_output_is_reported_not_failed(self):
        from the_librarian_mcp.server import Reader
        stale = b'{"fresh": false, "reasons": ["source changed: a.md"], "documents": 1}'
        self.assertTrue(Reader.stale_status(stale))
        self.assertFalse(Reader.stale_status(b"not json"))
        self.assertFalse(Reader.stale_status(b'{"fresh": true}'))

    async def test_stale_status_still_obeys_the_output_budget(self):
        from types import SimpleNamespace
        from unittest import mock
        from mcp.server.mcpserver.exceptions import ToolError
        from the_librarian_mcp.server import Reader
        reader = object.__new__(Reader)
        reader.config = Config(root=ROOT)
        stale = json.dumps({"fresh": False, "reasons": ["source changed: a.md"] * 50}).encode()
        done = SimpleNamespace(returncode=1, stdout=stale, stderr=b"stale")
        with mock.patch("the_librarian_mcp.server.anyio.run_process", mock.AsyncMock(return_value=done)):
            result = await reader.execute("status", [], 100000)
            self.assertIn('"fresh": false', result.text)
            with self.assertRaisesRegex(ToolError, "budget is 200"):
                await reader.execute("status", [], 200)

    async def test_opt_in_diagnostics_record_absence_without_the_query(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "kit"
            clone_release(root)
            setup = subprocess.run([sys.executable, str(root / "tools/initialize.py")],
                                   capture_output=True, text=True)
            self.assertEqual(setup.returncode, 0, setup.stderr)
            log = root / ".local/diagnostics/retrieval.jsonl"
            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-m", "the_librarian_mcp.server", "--root", str(root),
                      "--diagnostics-log", ".local/diagnostics/retrieval.jsonl"],
                env=dict(os.environ, PYTHONPATH=str(root / "tools/context-mcp/src")),
            )
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    response = await session.call_tool("search", {"query": "zzsecretsubject"})
                    self.assertFalse(response.is_error, response)
                    payload = json.loads(response.content[0].text)
                    self.assertEqual(payload["hits"], [])
                    self.assertEqual(payload["absence"]["classification"], "absent-corpus")
                    failure = await session.call_tool("search", {"query": "???"})
                    self.assertTrue(failure.is_error)
                    missing = await session.call_tool("get", {"locator": "documents/missing.md"})
                    self.assertTrue(missing.is_error)
                    await session.call_tool("status", {})
                    await session.call_tool("catalog", {})
            raw = log.read_text()
            self.assertNotIn("zzsecretsubject", raw)
            self.assertNotIn("documents/missing.md", raw)
            records = [json.loads(line) for line in raw.splitlines() if line.strip()]
            self.assertEqual(len(records), 3, "only search and reads are observed")
            self.assertEqual(records[0]["outcome"], "empty")
            self.assertEqual(records[0]["classification"], "absent-corpus")
            self.assertEqual((records[1]["operation"], records[1]["outcome"]), ("search", "error"))
            self.assertEqual((records[2]["operation"], records[2]["outcome"]), ("read", "error"))
            for record in records[1:]:
                self.assertTrue(record["error_type"].isidentifier())

    async def test_diagnostics_count_reads_without_recording_what_was_read(self):
        """A successful get is counted as a bare event, with no locator in the log."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "kit"
            clone_release(root)
            (root / "documents").mkdir(parents=True, exist_ok=True)
            (root / "documents/guide.md").write_text(
                "# Guide\n\n## Overview\n\nzzuniquesubject material for retrieval.\n")
            (root / "config/selection.json").write_text(json.dumps({
                "schema_version": 1, "audience": "authorized-local",
                "documents": [{"path": "documents/guide.md",
                               "role": "toolkit-documentation", "context": []}],
                "context_rules": {}, "renditions": []}))
            subprocess.run([sys.executable, str(root / "tools/initialize.py")],
                           capture_output=True, text=True, check=True)
            log = root / ".local/diagnostics/retrieval.jsonl"
            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-m", "the_librarian_mcp.server", "--root", str(root),
                      "--diagnostics-log", ".local/diagnostics/retrieval.jsonl"],
                env=dict(os.environ, PYTHONPATH=str(root / "tools/context-mcp/src")),
            )
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    found = await session.call_tool("search", {"query": "zzuniquesubject"})
                    self.assertFalse(found.is_error, found)
                    hits = json.loads(found.content[0].text)["hits"]
                    self.assertTrue(hits)
                    fetched = await session.call_tool("get", {"locator": hits[0]["locator"]})
                    self.assertFalse(fetched.is_error, fetched)
                    self.assertIn("zzuniquesubject", fetched.content[0].text)
            raw = log.read_text()
            for leaked in ("zzuniquesubject", "documents/guide.md", "guide", "Overview"):
                self.assertNotIn(leaked, raw)
            records = [json.loads(line) for line in raw.splitlines() if line.strip()]
            self.assertEqual([(r["operation"], r["outcome"]) for r in records],
                             [("search", "hit"), ("read", "hit")])
            self.assertNotIn("hits", records[1])
            summary = subprocess.run(
                [sys.executable, "-m", "tools.diagnostics.retrieval_log",
                 "--root", str(root), "report"], cwd=root,
                capture_output=True, text=True, check=True)
            report = json.loads(summary.stdout)
            self.assertEqual((report["searches"], report["reads"]), (1, 1))
            self.assertNotIn("read_per_answered_search", report)

    async def test_diagnostics_stay_off_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "kit"
            clone_release(root)
            subprocess.run([sys.executable, str(root / "tools/initialize.py")],
                           capture_output=True, text=True, check=True)
            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-m", "the_librarian_mcp.server", "--root", str(root),],
                env=dict(os.environ, PYTHONPATH=str(root / "tools/context-mcp/src")),
            )
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    await session.call_tool("search", {"query": "documentation"})
            self.assertFalse((root / ".local/diagnostics").exists())

    async def test_mcp_uses_instance_local_selection_and_storage_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "kit"
            clone_release(root)
            (root / "config/policy.local.json").write_text(json.dumps({
                "storage_roots": {
                    "catalog_home": ".local/custom/catalog",
                    "review_events_home": ".local/custom/review-events",
                    "context_index_db": ".local/custom/index.sqlite3",
                }
            }))
            (root / "documents").mkdir(exist_ok=True)
            (root / "documents/custom.md").write_text("# Custom\n\nLocal selection override token.\n")
            (root / "config/selection.local.json").write_text(json.dumps({
                "schema_version": 1,
                "audience": "authorized-local",
                "documents": [{"path": "documents/custom.md", "role": "guide", "context": []}],
                "context_rules": {},
            }))
            subprocess.run([sys.executable, str(root / "tools/initialize.py")],
                           capture_output=True, text=True, check=True)
            subprocess.run([sys.executable, "-m", "tools.context_index.context_index",
                            "--root", str(root), "build"],
                           cwd=root, capture_output=True, text=True, check=True)
            cfg = Config(root=root)
            self.assertEqual(cfg.manifest, Path("config/selection.local.json"))
            self.assertEqual(cfg.db, Path(".local/custom/index.sqlite3"))
            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-m", "the_librarian_mcp.server", "--root", str(root)],
                env=dict(os.environ, PYTHONPATH=str(root / "tools/context-mcp/src")),
            )
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    res = await session.call_tool("search", {"query": "override"})
                    payload = json.loads(res.content[0].text)
                    self.assertEqual(len(payload["hits"]), 1)
                    self.assertEqual(payload["hits"][0]["path"], "documents/custom.md")
                    self.assertEqual(payload["hits"][0]["confidence"], {"level": "normal", "reasons": []})
                    res = await session.call_tool("search", {"query": "override", "low_confidence": "exclude"})
                    payload = json.loads(res.content[0].text)
                    self.assertEqual((len(payload["hits"]), payload["low_confidence_excluded"]), (1, 0))
                    res = await session.call_tool("search", {"query": "override", "low_confidence": "hide"})
                    self.assertTrue(res.is_error)
                    res = await session.call_tool("status", {})
                    self.assertEqual(json.loads(res.content[0].text)["confidence"]["normal"], 1)
                    res = await session.call_tool("get_many", {"locators": [payload["hits"][0]["locator"]]})
                    many = json.loads(res.content[0].text)
                    self.assertEqual(many["format"], "qualified-many-full-v2")
                    self.assertEqual([d["confidence"]["level"] for d in many["documents"].values()], ["normal"])
                    self.assertEqual(many["confidence"]["level"], "normal")


if __name__ == "__main__":
    unittest.main()
