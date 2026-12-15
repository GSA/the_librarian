"""Exercise actual stdio MCP against an empty independent copy."""

import ast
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

from tests.support import READ_TOOLS, clone_release
from mcp.server.mcpserver.exceptions import ToolError
from the_librarian_mcp.config import TOOLKIT_FILES, Config, parser
from the_librarian_mcp.server import Reader


class Routing(unittest.TestCase):
    def line(self, command, **options):
        reader = Reader(Config(root=ROOT, **options))
        return reader.command_line(command, ["--x"], 5000)[3:]

    def test_each_command_runs_its_own_reader_module(self):
        root = ["--root", str(ROOT)]
        context = ["tools.context_index.context_index", *root, "--manifest", str(Config(root=ROOT).manifest),
                   "--db", str(Config(root=ROOT).db)]
        self.assertEqual(self.line("search"), [*context, "search", "--x"])
        self.assertEqual(self.line("review-events"), [*context, "review-events", "--x"])
        self.assertEqual(self.line("review-events", expose_catalog=True),
                         ["tools.review_events.event_reader", *root, "query", "--x"])
        for command, module, verb in (("learnings", "learnings", "list"), ("record-learning", "learnings", "record"),
                                      ("contradictions", "contradictions", "list"),
                                      ("propose-correction", "contradictions", "propose")):
            self.assertEqual(self.line(command), [f"tools.review_events.{module}", *root, "--max-chars=5000",
                                                  verb, "--x"])

    def test_an_unknown_command_is_refused(self):
        with self.assertRaisesRegex(ToolError, "Only the configured read operations"):
            self.line("record")


class MCPConfig(unittest.TestCase):
    def test_paths_are_derived_from_the_toolkit_root(self):
        config = Config(root=ROOT)
        self.assertEqual(config.toolkit_root, ROOT)
        self.assertEqual(config.context_module, "tools.context_index.context_index")
        self.assertEqual(config.event_module, "tools.review_events.event_reader")
        self.assertEqual(config.diagnostics_path, ROOT / "tools/diagnostics/retrieval_log.py")
        self.assertLessEqual(TOOLKIT_FILES, set(json.loads((ROOT / "release-files.json").read_text())))

    def test_toolkit_files_include_every_module_they_import_at_top_level(self):
        """A trusted clone is checked only for TOOLKIT_FILES, so each tools.* module they import must be listed."""
        def modules(node):
            if isinstance(node, ast.Import):
                return [alias.name for alias in node.names]
            if node.level or not node.module:
                return []
            return [node.module] + [f"{node.module}.{alias.name}" for alias in node.names]

        missing = set()
        for name in sorted(TOOLKIT_FILES):
            if not name.endswith(".py"):
                continue
            tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
            for node in tree.body:
                if not isinstance(node, (ast.Import, ast.ImportFrom)):
                    continue
                for module in modules(node):
                    if not module.startswith("tools."):
                        continue
                    path = module.replace(".", "/")
                    for candidate in (path + ".py", path + "/__init__.py"):
                        if (ROOT / candidate).is_file() and candidate not in TOOLKIT_FILES:
                            missing.add((name, candidate))
        self.assertEqual(sorted(missing), [])

    def test_incomplete_clone_missing_new_dependencies_is_rejected(self):
        for missing in ("tools/signed_json.py", "tools/context_index/cli.py", "tools/catalog/contracts.py",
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
                    self.assertEqual({t.name for t in tools.tools}, READ_TOOLS)
                    for tool, arguments in (
                        ("status", {}), ("search", {"query": "documentation"}),
                        ("catalog", {}), ("review_events", {"scope": "documentation"}), ("learnings", {}),
                        ("contradictions", {}),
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
                    response = await session.call_tool("propose_correction", {})
                    self.assertTrue(response.is_error)
                    response = await session.call_tool("catalog", {"summary": True})
                    self.assertFalse(response.is_error, response)
                    summary = json.loads(response.content[0].text)
                    self.assertEqual(summary["total"], 0)
                    self.assertEqual(summary["by_kind"], {})
                    self.assertEqual(summary["state"]["scope"], "published-selection")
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
                    # Kata 10ee: version-pinned reads.
                    hit = payload["hits"][0]["locator"]
                    seen = next(iter(many["documents"].values()))["source_hash"]
                    res = await session.call_tool("get", {"locator": hit, "expected_source_hash": seen})
                    self.assertTrue(json.loads(res.content[0].text)["pieces"])
                    res = await session.call_tool("get", {"locator": hit, "expected_source_hash": "0" * 64})
                    stale = json.loads(res.content[0].text)
                    self.assertEqual((stale["status"], stale["current_source_hash"], stale["replacement_locator"]),
                                     ("stale", seen, hit))
                    self.assertNotIn("pieces", stale)
                    res = await session.call_tool("get_many", {
                        "locators": [hit, "documents/custom.md"],
                        "expected_source_hashes": {hit: "0" * 64}})
                    requests = json.loads(res.content[0].text)["requests"]
                    self.assertEqual([r.get("status") for r in requests], ["stale", None])
                    self.assertTrue(requests[1]["packet"]["pieces"])
                    res = await session.call_tool("get", {"locator": hit, "expected_source_hash": "ABC"})
                    self.assertTrue(res.is_error)
                    # Kata 252m: as_of is accepted by every read tool; no declaration means current.
                    for tool, arguments in (("search", {"query": "override"}), ("get", {"locator": hit}),
                                            ("get_many", {"locators": [hit]})):
                        res = await session.call_tool(tool, {**arguments, "as_of": "2025-02-01"})
                        self.assertFalse(res.is_error, tool)
                        self.assertEqual(json.loads(res.content[0].text)["as_of"], "2025-02-01", tool)
                    res = await session.call_tool("status", {"as_of": "2025-02-01"})
                    self.assertEqual(json.loads(res.content[0].text)["validity"], {"store": "absent"})
                    for tool, arguments in (("search", {"query": "override"}), ("get", {"locator": hit}),
                                            ("get_many", {"locators": [hit]}), ("status", {})):
                        res = await session.call_tool(tool, {**arguments, "as_of": "yesterday"})
                        self.assertTrue(res.is_error, tool)
                    # Kata rv07: outline and paged get through the adapter, with budget refusals.
                    res = await session.call_tool("outline", {"locator": "documents/custom.md"})
                    outline = json.loads(res.content[0].text)
                    self.assertEqual([(item["title"], item["depth"]) for item in outline["sections"]],
                                     [("documents/custom.md", 0), ("Custom", 1)])
                    res = await session.call_tool("outline", {"locator": "documents/custom.md",
                                                              "max_output_chars": 100})
                    self.assertTrue(res.is_error)
                    self.assertIn("Complete serialized output requires", res.content[0].text)
                    res = await session.call_tool("get", {"locator": hit, "offset": 0, "max_chars": 80})
                    page = json.loads(res.content[0].text)
                    self.assertEqual((page["page"]["offset"], page["page"]["complete"]), (0, True))
                    res = await session.call_tool("get", {"locator": hit, "offset": 3})
                    self.assertTrue(res.is_error)
                    self.assertIn("line boundary", res.content[0].text)
                    res = await session.call_tool("get", {"locator": hit, "offset": -1})
                    self.assertTrue(res.is_error)
                    res = await session.call_tool("outline", {"locator": "documents/missing.md"})
                    self.assertTrue(res.is_error)
                    # Kata zwx6: candidate numeric conflicts are read-only and bounded.
                    res = await session.call_tool("find_conflicts", {"query": "override"})
                    self.assertFalse(res.is_error)
                    found = json.loads(res.content[0].text)
                    self.assertEqual((found["command"], found["conflicts"], found["hits_examined"]),
                                     ("find-conflicts", [], 1))
                    for arguments in ({"query": "override", "limit": 21}, {"query": "override", "limit": 0}):
                        res = await session.call_tool("find_conflicts", arguments)
                        self.assertTrue(res.is_error, arguments)


class MCPSupersession(unittest.IsolatedAsyncioTestCase):
    """Kata ne30: correction_of supersession and replacement locators across v1 -> v2 -> v3."""

    @staticmethod
    def _transport(reject_token=None):
        def fake(model, messages):
            content = messages[-1]["content"]
            payload = json.loads(content)
            decision = "reject" if reject_token and reject_token in content else "accept"
            reply = {
                "decision": decision,
                "inspected_records": [r["i"] for r in payload["records"]],
                "inspected_warnings": [w["ref"] for w in payload["warnings"]],
                "contradictions": [], "missing_evidence": [],
                "explanation": "Synthetic standing review for supersession test.",
            }
            return {"content": json.dumps(reply),
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
        return fake

    @staticmethod
    def _seal(inbox):
        for path in [inbox, *inbox.rglob("*")]:
            if not path.is_symlink():
                path.chmod(0o555 if path.is_dir() else 0o444)

    @staticmethod
    def _writable(inbox):
        for path in [inbox, *inbox.rglob("*")]:
            if not path.is_symlink():
                path.chmod(0o755 if path.is_dir() else 0o644)

    async def test_mcp_reports_superseded_and_replacement_locators_across_v1_v2_v3_chain(self):
        from contextlib import closing
        import sqlite3
        from tools.catalog import catalog_store as catalog
        from tools.context_index import context_index as index
        from tools.intake import cohort, deselect, store

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root = base / "kit"
            inbox = base / "inbox"
            clone_release(root)
            subprocess.run([sys.executable, str(root / "tools/initialize.py"), "--root", str(root)],
                           capture_output=True, text=True, check=True)
            store.initialize(root)
            (root / "documents").mkdir(exist_ok=True)
            (root / "documents/context.md").write_text("# Context\n\nMaintained cohort context.\n")
            inbox.mkdir()
            (inbox / "ticket.md").write_bytes(
                b"# Ticket\n\nAlpha v1 secret-old-v1-body.\n\n## Removed In V3\n\nGone later.\n"
            )
            (inbox / "revoked.md").write_bytes(b"# Revoked\n\nRevoked secret-revoked-body.\n")
            (inbox / "rejected.md").write_bytes(b"# Rejected\n\nRejected secret-rejected-body.\n")
            self._seal(inbox)

            qualify = lambda: cohort.qualify(
                root, inbox, system="collector", actor="cohort-runner",
                policy_path="config/standing-policy.local.json",
                manifest="config/selection.local.json",
                model="gpt-5.6-terra",
                transport=self._transport(reject_token="secret-rejected-body"),
                context=["documents/context.md"],
            )
            r1 = qualify()
            v1_entry = next(e for e in r1["entries"] if e["relative"] == "ticket.md")
            revoked_entry = next(e for e in r1["entries"] if e["relative"] == "revoked.md")
            rejected_entry = next(e for e in r1["entries"] if e["relative"] == "rejected.md")
            self.assertEqual(rejected_entry["qualification"], "rejected")

            # Revoke revoked.md via deselect so it has no active selected head.
            deselect.deselect(root, manifest="config/selection.local.json",
                              receipts=[revoked_entry["receipt_id"]],
                              actor="operator", reason="Revoke obsolete ticket.", apply=True)

            # Update ticket.md to v2.
            self._writable(inbox)
            (inbox / "ticket.md").write_bytes(
                b"# Ticket\n\nAlpha v2 secret-old-v2-body.\n\n## Removed In V3\n\nStill in v2.\n"
            )
            self._seal(inbox)
            r2 = qualify()
            v2_entry = next(e for e in r2["entries"] if e["relative"] == "ticket.md")
            self.assertNotEqual(v2_entry["receipt_id"], v1_entry["receipt_id"])

            # Update ticket.md to v3 (dropping the second heading so #heading-5 is absent in v3).
            self._writable(inbox)
            (inbox / "ticket.md").write_bytes(b"# Ticket\n\nAlpha v3 current-v3-body.\n")
            self._seal(inbox)
            r3 = qualify()
            v3_entry = next(e for e in r3["entries"] if e["relative"] == "ticket.md")
            self.assertNotEqual(v3_entry["receipt_id"], v2_entry["receipt_id"])

            # Verify pinned_identity == inputs(keep=False)[1] and schema check in freshness.
            manifest_path = root / "config/selection.local.json"
            config, manifest_hash = index.load_manifest(manifest_path, root)
            api = index.rendition_api(root)
            self.assertEqual(
                index.renditions.pinned_identity(root, config, api),
                index.renditions.inputs(root, config, api, keep=False)[1],
            )
            db_path = root / cohort.DEFAULT_INDEX
            with closing(index.readonly(db_path)) as db:
                self.assertEqual(index.freshness(db, root, manifest_path, db_path, config, manifest_hash), [])

            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-m", "the_librarian_mcp.server", "--root", str(root)],
                env=dict(os.environ, PYTHONPATH=str(root / "tools/context-mcp/src")),
            )
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    status_res = await session.call_tool("status", {})
                    self.assertFalse(status_res.is_error, status_res)
                    status_payload = json.loads(status_res.content[0].text)
                    self.assertEqual(status_payload["superseded_receipts"], 2)

                    # 1. Requesting v1 (#heading-1, which still exists in v3) returns status="superseded"
                    # pointing directly to v3's receipt, section locator, and document locator.
                    v1_sec = v1_entry["rendition"] + "#heading-1"
                    res_v1 = await session.call_tool("get", {"locator": v1_sec})
                    self.assertFalse(res_v1.is_error, res_v1)
                    raw_v1 = res_v1.content[0].text
                    self.assertNotIn("secret-old-v1-body", raw_v1)
                    self.assertNotIn(v1_entry["sha256"], raw_v1)
                    p_v1 = json.loads(raw_v1)
                    self.assertEqual(p_v1["status"], "superseded")
                    self.assertEqual(p_v1["requested_locator"], v1_sec)
                    self.assertEqual(p_v1["receipt_id"], v1_entry["receipt_id"])
                    self.assertEqual(p_v1["superseded_by_receipt"], v3_entry["receipt_id"])
                    self.assertEqual(p_v1["replacement_document_locator"], v3_entry["rendition"])
                    self.assertEqual(p_v1["replacement_section_locator"], v3_entry["rendition"] + "#heading-1")
                    self.assertEqual(p_v1["replacement_locator"], v3_entry["rendition"] + "#heading-1")
                    self.assertEqual(
                        p_v1["replacement_locators"],
                        [v3_entry["rendition"] + "#heading-1", v3_entry["rendition"]],
                    )
                    self.assertIs(p_v1["anchor_present"], True)
                    self.assertTrue(p_v1["published_at"])
                    self.assertNotIn("pieces", p_v1)

                    # 2. Requesting v2 (#heading-5, which was removed in v3) reports anchor_present=False
                    # and falls back to v3's document base locator.
                    v2_removed_anchor = v2_entry["rendition"] + "#heading-5"
                    res_v2 = await session.call_tool("get", {"locator": v2_removed_anchor, "format": "compact"})
                    self.assertFalse(res_v2.is_error, res_v2)
                    raw_v2 = res_v2.content[0].text
                    self.assertNotIn("secret-old-v2-body", raw_v2)
                    p_v2 = json.loads(raw_v2)
                    self.assertEqual(p_v2["status"], "superseded")
                    self.assertEqual(p_v2["format"], "qualified-compact-v2")
                    self.assertEqual(p_v2["receipt_id"], v2_entry["receipt_id"])
                    self.assertEqual(p_v2["superseded_by_receipt"], v3_entry["receipt_id"])
                    self.assertEqual(p_v2["replacement_document_locator"], v3_entry["rendition"])
                    self.assertIsNone(p_v2["replacement_section_locator"])
                    self.assertEqual(p_v2["replacement_locator"], v3_entry["rendition"])
                    self.assertEqual(p_v2["replacement_locators"], [v3_entry["rendition"]])
                    self.assertIs(p_v2["anchor_present"], False)
                    self.assertEqual(p_v2["published_at"], p_v1["published_at"])

                    # 3. Requesting v2 base document locator (no #anchor) reports anchor_present=None.
                    res_v2_doc = await session.call_tool("get", {"locator": v2_entry["rendition"]})
                    self.assertFalse(res_v2_doc.is_error, res_v2_doc)
                    p_v2_doc = json.loads(res_v2_doc.content[0].text)
                    self.assertEqual(p_v2_doc["status"], "superseded")
                    self.assertIsNone(p_v2_doc["anchor_present"])
                    self.assertIsNone(p_v2_doc["replacement_section_locator"])
                    self.assertEqual(p_v2_doc["replacement_locator"], v3_entry["rendition"])
                    self.assertEqual(p_v2_doc["replacement_locators"], [v3_entry["rendition"]])

                    # 4. Following the replacement_locator with get succeeds and returns v3 content.
                    res_v3 = await session.call_tool("get", {"locator": p_v1["replacement_locator"]})
                    self.assertFalse(res_v3.is_error, res_v3)
                    self.assertIn("current-v3-body", res_v3.content[0].text)

                    # 4b. The fallback replacement locators (removed anchor, bare old document) also
                    # retrieve: the bare rendition path returns the document's records.
                    for fallback in (p_v2["replacement_locator"], p_v2_doc["replacement_locator"],
                                     p_v1["replacement_document_locator"]):
                        res_doc = await session.call_tool("get", {"locator": fallback})
                        self.assertFalse(res_doc.is_error, res_doc)
                        doc_packet = json.loads(res_doc.content[0].text)
                        self.assertNotIn("status", doc_packet)
                        self.assertEqual(doc_packet["requested_locator"], v3_entry["rendition"])
                        self.assertIn("current-v3-body", res_doc.content[0].text)
                        self.assertNotIn("secret-old", res_doc.content[0].text)

                    # 5. get_many handles mixed superseded (v1, v2) and active (v3) locators.
                    res_many = await session.call_tool("get_many", {
                        "locators": [v1_sec, v2_removed_anchor, p_v1["replacement_locator"]],
                    })
                    self.assertFalse(res_many.is_error, res_many)
                    many_payload = json.loads(res_many.content[0].text)
                    self.assertNotIn("secret-old-v1-body", res_many.content[0].text)
                    self.assertNotIn("secret-old-v2-body", res_many.content[0].text)
                    reqs = many_payload["requests"]
                    self.assertEqual(len(reqs), 3)
                    self.assertEqual(reqs[0]["status"], "superseded")
                    self.assertEqual(reqs[0]["packet"]["status"], "superseded")
                    self.assertEqual(reqs[0]["packet"]["superseded_by_receipt"], v3_entry["receipt_id"])
                    self.assertEqual(reqs[0]["packet"]["replacement_locator"], v3_entry["rendition"] + "#heading-1")
                    self.assertEqual(reqs[1]["status"], "superseded")
                    self.assertEqual(reqs[1]["packet"]["anchor_present"], False)
                    self.assertEqual(reqs[1]["packet"]["replacement_locator"], v3_entry["rendition"])
                    self.assertTrue(reqs[2]["packet"]["pieces"])

                    # 5b. Kata rv07: outline reports superseded receipts without text, never old headings,
                    # and a paged read of a superseded locator is superseded too; outline of v3 works.
                    res_outline = await session.call_tool("outline", {"locator": v1_sec})
                    self.assertFalse(res_outline.is_error, res_outline)
                    superseded_outline = json.loads(res_outline.content[0].text)
                    self.assertEqual((superseded_outline["command"], superseded_outline["status"]),
                                     ("outline", "superseded"))
                    self.assertEqual(superseded_outline["replacement_locator"], v3_entry["rendition"] + "#heading-1")
                    self.assertNotIn("sections", superseded_outline)
                    self.assertNotIn("secret-old-v1-body", res_outline.content[0].text)
                    res_paged = await session.call_tool("get", {"locator": v1_sec, "offset": 0})
                    self.assertEqual(json.loads(res_paged.content[0].text)["status"], "superseded")
                    res_current = await session.call_tool("outline", {"locator": v3_entry["rendition"]})
                    current = json.loads(res_current.content[0].text)
                    self.assertNotIn("status", current)
                    self.assertEqual([item["title"] for item in current["sections"]], ["Ticket"])
                    self.assertEqual(current["sections"][0]["locator"], v3_entry["rendition"] + "#heading-1")

                    # 6. Boundary checks (#azg7): revoked, rejected, and unknown receipts fail with
                    # Locator not indexed and leak zero metadata; unknown anchor on active v3 also fails.
                    for bad_locator in (
                        revoked_entry["rendition"] + "#line-1",
                        rejected_entry["rendition"] + "#line-1",
                        f"data/extractions/.local/D999/{'a' * 64}/extraction.json#line-1",
                        v3_entry["rendition"] + "#missing-anchor",
                    ):
                        with self.subTest(bad_locator=bad_locator):
                            bad_res = await session.call_tool("get", {"locator": bad_locator})
                            self.assertTrue(bad_res.is_error)
                            self.assertIn("Locator not indexed", bad_res.content[0].text)
                            self.assertNotIn("secret-revoked-body", bad_res.content[0].text)
                            self.assertNotIn("secret-rejected-body", bad_res.content[0].text)

            # 7. Legacy catalog (without lookup indexes) and audience/coverage boundary checks.
            from tools.catalog import pins
            expected_superseded = index.renditions.superseded(root, config, api)
            self.assertEqual([r["receipt_id"] for r in expected_superseded],
                             sorted([v1_entry["receipt_id"], v2_entry["receipt_id"]], key=lambda r: int(r[1:])))
            with pins.snapshot(root, write=False) as snap:
                snap.indexed = False
                self.assertEqual(index.renditions._superseded(snap, config["renditions"], api),
                                 expected_superseded)
            v2_orig = next(
                r for r in catalog.read_records(root, receipt=v2_entry["receipt_id"])["records"]
                if r["kind"] == "artifact" and r["data"]["role"] == "original"
            )
            v2_orig["data"]["audience"] = "human"
            catalog.submit(root, [v2_orig], actor="operator", request_id="restrict-v2-audience",
                           expected_state=catalog.status(root)["state_token"],
                           reason="Mark v2 original human-only")
            config, manifest_hash = index.load_manifest(manifest_path, root)
            index.build(root, manifest_path, db_path, config, manifest_hash)
            with closing(index.readonly(db_path)) as db:
                rows = db.execute("SELECT receipt_id FROM superseded_receipts").fetchall()
                self.assertEqual(rows, [])
            with closing(sqlite3.connect(db_path)) as db:
                db.execute("DROP TABLE superseded_receipts")
                db.commit()
            with closing(index.readonly(db_path)) as db:
                self.assertIn("supersession schema missing; run build",
                              index.freshness(db, root, manifest_path, db_path, config, manifest_hash))


if __name__ == "__main__":
    unittest.main()
