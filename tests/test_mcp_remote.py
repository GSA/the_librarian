"""Remote Streamable-HTTP exposure: authentication gate, probes, startup refusals and a real server."""

import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from mcp import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

from tests.support import READ_TOOLS, clone_release
from the_librarian_mcp import remote

TOKEN = "t" * 40
OTHER = "o" * 40


def call(app, path="/mcp", method="GET", headers=()):
    """Drive an ASGI app once; return (status, headers, body)."""
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": method, "path": path, "headers": [
        (key.lower().encode(), value.encode()) for key, value in headers]}
    asyncio.run(app(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], dict(start["headers"]), body


async def ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"inner"})


def private_file(directory, name, text, mode=0o600):
    path = Path(directory) / name
    path.write_text(text)
    path.chmod(mode)
    return path


class Gate(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def bearer(self, *tokens):
        path = private_file(self.directory.name, "tokens", "\n".join(["# rotation", *tokens, ""]))
        return remote.Gate(ok_app, remote.Authenticator(bearer_token_files=(path,)))

    def test_bearer_token_is_required_for_mcp_and_unknown_paths(self):
        gate = self.bearer(TOKEN, OTHER)
        for path in ("/mcp", "/other"):
            status, headers, _ = call(gate, path)
            self.assertEqual(status, 401, path)
            self.assertEqual(headers[b"www-authenticate"], b"Bearer")
        for wrong in ("Bearer nope", "Basic " + TOKEN, TOKEN, "Bearer", "Bearer " + TOKEN + "x"):
            self.assertEqual(call(gate, headers=[("authorization", wrong)])[0], 401, wrong)
        for good in (TOKEN, OTHER):
            self.assertEqual(call(gate, headers=[("authorization", "Bearer " + good)])[0], 200)

    def test_probes_need_no_credentials_and_expose_nothing_else(self):
        gate = self.bearer(TOKEN)
        for path in ("/healthz", "/readyz"):
            self.assertEqual(call(gate, path)[0], 200)
        self.assertEqual(call(gate, "/healthz", method="POST")[0], 401)

    def test_proxy_header_mode_requires_the_header_and_an_allowed_value(self):
        allowed = private_file(self.directory.name, "subjects", "alice\n# comment\nbob\n")
        gate = remote.Gate(ok_app, remote.Authenticator(proxy_header="X-Auth-Subject", proxy_allowed_file=allowed))
        self.assertEqual(call(gate)[0], 401)
        self.assertEqual(call(gate, headers=[("x-auth-subject", "mallory")])[0], 401)
        self.assertEqual(call(gate, headers=[("x-auth-subject", "bob")])[0], 200)
        open_gate = remote.Gate(ok_app, remote.Authenticator(proxy_header="X-Auth-Subject"))
        self.assertEqual(call(open_gate)[0], 401)
        self.assertEqual(call(open_gate, headers=[("x-auth-subject", "anyone")])[0], 200)

    def test_token_files_must_be_private_and_strong(self):
        for text, mode, message in (
            (TOKEN, 0o644, "other users"),
            (TOKEN, 0o604, "other users"),
            ("short", 0o600, "at least 32"),
            ("# only a comment\n", 0o600, "no tokens"),
        ):
            with self.subTest(text=text, mode=mode):
                path = private_file(self.directory.name, "bad", text, mode)
                with self.assertRaisesRegex(ValueError, message):
                    remote.Authenticator(bearer_token_files=(path,))
        with self.assertRaisesRegex(ValueError, "missing|regular"):
            remote.Authenticator(bearer_token_files=(Path(self.directory.name) / "absent",))

    def test_group_readable_token_files_are_allowed_for_orchestrator_mounts(self):
        path = private_file(self.directory.name, "mounted", TOKEN, 0o640)
        gate = remote.Gate(ok_app, remote.Authenticator(bearer_token_files=(path,)))
        self.assertEqual(call(gate, headers=[("authorization", "Bearer " + TOKEN)])[0], 200)

    def test_tokens_from_environment_variables(self):
        auth = remote.Authenticator(bearer_token_envs=("A", "B"), environ={"A": TOKEN, "B": f"{OTHER}, {TOKEN}x"})
        gate = remote.Gate(ok_app, auth)
        for good in (TOKEN, OTHER, TOKEN + "x"):
            self.assertEqual(call(gate, headers=[("authorization", "Bearer " + good)])[0], 200)
        self.assertEqual(call(gate, headers=[("authorization", "Bearer nope")])[0], 401)
        for environ, message in (({}, "holds no bearer"), ({"A": "short"}, "at least 32")):
            with self.assertRaisesRegex(ValueError, message):
                remote.Authenticator(bearer_token_envs=("A",), environ=environ)
        with self.assertRaisesRegex(ValueError, "either"):
            remote.Authenticator(bearer_token_envs=("A",), proxy_header="X-User", environ={"A": TOKEN})

    def test_explicit_open_mode_lets_requests_through_and_is_not_the_default(self):
        self.assertEqual(call(remote.Gate(ok_app, remote.Authenticator(), open_access=True))[0], 200)
        self.assertEqual(call(remote.Gate(ok_app, remote.Authenticator()))[0], 401)

    def test_bearer_and_proxy_header_cannot_be_combined(self):
        path = private_file(self.directory.name, "tokens", TOKEN)
        with self.assertRaisesRegex(ValueError, "either"):
            remote.Authenticator(bearer_token_files=(path,), proxy_header="X-Auth-Subject")

    def test_proxy_header_name_must_be_a_header_token(self):
        for name in ("Bad Name", "x:y", ""):
            with self.assertRaisesRegex(ValueError, "header"):
                remote.Authenticator(proxy_header=name)


class Startup(unittest.TestCase):
    def test_non_loopback_bind_needs_authentication_and_open_mode_needs_loopback(self):
        enabled = remote.Authenticator(proxy_header="X-Auth-Subject")
        disabled = remote.Authenticator()
        remote.check_bind("0.0.0.0", enabled)
        remote.check_bind("127.0.0.1", disabled, insecure_no_auth=True)
        remote.check_bind("localhost", enabled)
        for host, auth, insecure in (("0.0.0.0", disabled, False), ("0.0.0.0", disabled, True),
                                     ("127.0.0.1", disabled, False), ("", enabled, False)):
            with self.subTest(host=host, insecure=insecure), self.assertRaises(ValueError):
                remote.check_bind(host, auth, insecure_no_auth=insecure)

    def test_port_range(self):
        for port in (-1, 65536):
            with self.assertRaises(ValueError):
                remote.check_port(port)
        remote.check_port(8080)


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def fetch(url, headers=None):
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        with error:  # an unclosed HTTPError is a ResourceWarning, which CI treats as a failure
            return error.code, error.read()


class LiveServer(unittest.IsolatedAsyncioTestCase):
    """A real uvicorn process over an initialized empty instance."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / "kit"
        clone_release(self.root)
        subprocess.run([sys.executable, str(self.root / "tools/initialize.py")],
                       capture_output=True, text=True, check=True)
        self.token = private_file(self.directory.name, "token", TOKEN)
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.process = None
        self.addCleanup(self.stop)

    def start(self, *extra):
        self.process = subprocess.Popen(
            [sys.executable, "-m", "the_librarian_mcp.server", "--root", str(self.root),
             "--transport", "streamable-http", "--host", "127.0.0.1", "--port", str(self.port),
             "--bearer-token-file", str(self.token), *extra],
            env=dict(os.environ, PYTHONPATH=str(self.root / "tools/context-mcp/src")),
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                self.fail(self.process.stderr.read().decode())
            try:
                if fetch(self.url + "/healthz")[0] == 200:
                    return
            except OSError:
                time.sleep(0.1)
        self.fail("server did not start")

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            self.process.wait(timeout=15)
        if self.process is not None and self.process.stderr:
            self.process.stderr.close()

    def snapshot(self):
        return {str(p): (p.stat().st_mtime_ns, p.stat().st_size)
                for p in sorted(self.root.rglob("*")) if p.is_file() and "__pycache__" not in p.parts}

    async def test_probes_auth_and_tools_over_http_without_writing_the_instance(self):
        # The intake worker's store_audit step records the validation receipts a reader trusts.
        subprocess.run([sys.executable, "-m", "tools.store_audit", "--root", str(self.root)],
                       cwd=self.root, capture_output=True, text=True, check=True)
        self.start()
        before = self.snapshot()
        self.assertEqual(fetch(self.url + "/healthz"), (200, b'{"status":"ok"}'))
        status, body = fetch(self.url + "/readyz")
        self.assertEqual((status, json.loads(body)), (200, {"ready": True}))
        self.assertEqual(fetch(self.url + "/mcp")[0], 401)
        client = create_mcp_http_client(headers={"Authorization": "Bearer " + TOKEN})
        async with client, streamable_http_client(self.url + "/mcp", http_client=client) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                names = {tool.name for tool in (await session.list_tools()).tools}
                self.assertEqual(names, READ_TOOLS)
                for tool, arguments in (("status", {}), ("search", {"query": "documentation"}),
                                        ("catalog", {}), ("catalog", {"summary": True}),
                                        ("review_events", {"scope": "x"}), ("learnings", {}),
                                        ("contradictions", {})):
                    response = await session.call_tool(tool, arguments)
                    self.assertFalse(response.is_error, (tool, response))
        after = self.snapshot()
        changed = {Path(k).relative_to(self.root).as_posix() for k in after.keys() | before.keys()
                   if before.get(k) != after.get(k)}
        # The review-event reader refreshes its best-effort validation cache; nothing else may change.
        self.assertLessEqual({name for name in changed if not name.endswith("/.local/read-validation.json")},
                             set(), "serving reads must not write the instance")

    async def test_readyz_reports_an_unreadable_index_without_detail(self):
        self.start()
        db = self.root / "tools/context_index/.local/index.sqlite3"
        db.write_bytes(b"not an index")
        status, body = fetch(self.url + "/readyz")
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body), {"ready": False, "reason": "index-unavailable"})
        self.assertNotIn(str(self.root).encode(), body)
        self.assertEqual(fetch(self.url + "/healthz")[0], 200)

    async def test_loopback_insecure_mode_serves_mcp_without_credentials(self):
        self.process = subprocess.Popen(
            [sys.executable, "-m", "the_librarian_mcp.server", "--root", str(self.root),
             "--transport", "streamable-http", "--port", str(self.port), "--insecure-no-auth"],
            env=dict(os.environ, PYTHONPATH=str(self.root / "tools/context-mcp/src")),
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if fetch(self.url + "/healthz")[0] == 200:
                    break
            except OSError:
                time.sleep(0.1)
        client = create_mcp_http_client()
        async with client, streamable_http_client(self.url + "/mcp", http_client=client) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                response = await session.call_tool("status", {})
                self.assertFalse(response.is_error, response)

    async def test_stdio_transport_is_unchanged_and_refuses_http_options(self):
        result = subprocess.run(
            [sys.executable, "-m", "the_librarian_mcp.server", "--root", str(self.root),
             "--bearer-token-file", str(self.token)],
            env=dict(os.environ, PYTHONPATH=str(self.root / "tools/context-mcp/src")),
            capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("streamable-http", result.stderr)

    async def test_unauthenticated_non_loopback_start_is_refused(self):
        result = subprocess.run(
            [sys.executable, "-m", "the_librarian_mcp.server", "--root", str(self.root),
             "--transport", "streamable-http", "--host", "0.0.0.0", "--port", str(self.port)],
            env=dict(os.environ, PYTHONPATH=str(self.root / "tools/context-mcp/src")),
            capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 2)
        self.assertIn("authentication", result.stderr)


SELECTION = {"schema_version": 1, "audience": "authorized-local",
             "documents": [{"path": "documents/guide.md", "role": "toolkit-documentation", "context": []}],
             "context_rules": {}, "renditions": []}


def build(root):
    return subprocess.run([sys.executable, "-B", "-m", "tools.context_index.context_index", "--root", str(root),
                           "build"], cwd=root, capture_output=True, text=True)


def search(root, word):
    return subprocess.run([sys.executable, "-B", "-m", "tools.context_index.context_index", "--root", str(root),
                           "search", word], cwd=root, capture_output=True, text=True)


class PublishedIndex(unittest.IsolatedAsyncioTestCase):
    """The reader side of the intake/MCP split: read-only stores and atomic index swaps."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.cleanup)
        self.root = Path(self.directory.name) / "kit"
        clone_release(self.root)
        (self.root / "documents").mkdir()
        self.guide = self.root / "documents/guide.md"
        self.guide.write_text("# Guide\n\nalphaword material.\n")
        (self.root / "config/selection.json").write_text(json.dumps(SELECTION))
        subprocess.run([sys.executable, str(self.root / "tools/initialize.py")], capture_output=True, text=True,
                       check=True)
        self.token = private_file(self.directory.name, "token", TOKEN)
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.process = None

    def cleanup(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            self.process.wait(timeout=15)
        if self.process is not None:
            self.process.stderr.close()
        self.directory.cleanup()

    def start(self):
        self.process = subprocess.Popen(
            [sys.executable, "-m", "the_librarian_mcp.server", "--root", str(self.root),
             "--transport", "streamable-http", "--port", str(self.port), "--bearer-token-file", str(self.token)],
            env=dict(os.environ, PYTHONPATH=str(self.root / "tools/context-mcp/src")),
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if fetch(self.url + "/healthz")[0] == 200:
                    return
            except OSError:
                time.sleep(0.1)
        self.fail("server did not start")

    async def tool(self, name, arguments):
        client = create_mcp_http_client(headers={"Authorization": "Bearer " + TOKEN})
        async with client, streamable_http_client(self.url + "/mcp", http_client=client) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                return await session.call_tool(name, arguments)

    def files(self):
        return {p.relative_to(self.root).as_posix(): (p.stat().st_mtime_ns, p.stat().st_size, p.stat().st_mode)
                for p in self.root.rglob("*") if p.is_file() and "__pycache__" not in p.parts}

    async def test_serving_every_read_tool_after_the_workers_audit_writes_nothing(self):
        build(self.root)
        subprocess.run([sys.executable, "-B", "-m", "tools.store_audit", "--root", str(self.root)],
                       cwd=self.root, capture_output=True, text=True, check=True)
        before = self.files()
        self.start()
        for tool, arguments in (("status", {}), ("search", {"query": "alphaword"}), ("catalog", {}),
                                ("catalog", {"summary": True}), ("review_events", {"scope": "x"}),
                                ("learnings", {}), ("contradictions", {})):
            response = await self.tool(tool, arguments)
            self.assertFalse(response.is_error, (tool, response))
        found = json.loads((await self.tool("search", {"query": "alphaword"})).content[0].text)
        self.assertEqual(len(found["hits"]), 1)
        self.assertEqual(fetch(self.url + "/readyz")[0], 200)
        # The review-event reader refreshes a best-effort cache; no store, index or config file may change.
        after = self.files()
        changed = {n for n in before.keys() | after.keys() if before.get(n) != after.get(n)}
        self.assertEqual({n for n in changed if not n.endswith("/.local/read-validation.json")}, set())

    async def test_record_learning_is_not_offered_remotely_by_default(self):
        build(self.root)
        self.start()
        tools = {t.name for t in (await self._list()).tools}
        self.assertNotIn("record_learning", tools)
        self.assertNotIn("propose_correction", tools)

    async def _list(self):
        client = create_mcp_http_client(headers={"Authorization": "Bearer " + TOKEN})
        async with client, streamable_http_client(self.url + "/mcp", http_client=client) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                return await session.list_tools()

    async def test_a_republished_index_is_served_without_a_restart_and_staleness_is_not_ready(self):
        build(self.root)
        self.start()
        self.assertEqual(fetch(self.url + "/readyz")[0], 200)
        self.guide.write_text("# Guide\n\nbetaword material.\n")
        time.sleep(remote.READY_CACHE_SECONDS + 0.5)
        # A changed document is stale alone: the snapshot stays ready and the document is left out.
        self.assertEqual(fetch(self.url + "/readyz")[0], 200)
        changed = json.loads((await self.tool("search", {"query": "betaword"})).content[0].text)
        self.assertEqual(changed["hits"], [])
        self.assertEqual([item["path"] for item in changed["stale_paths"]], ["documents/guide.md"])
        # A whole-index change is not ready and refuses reads.
        (self.root / "config/policy.local.json").write_text(json.dumps({"excluded_name_patterns": ["zzz"]}))
        time.sleep(remote.READY_CACHE_SECONDS + 0.5)
        status, body = fetch(self.url + "/readyz")
        self.assertEqual((status, json.loads(body)["reason"]), (503, "index-stale"))
        stale = await self.tool("search", {"query": "betaword"})
        self.assertTrue(stale.is_error, "a stale index refuses reads instead of serving old text")
        (self.root / "config/policy.local.json").unlink()
        self.assertEqual(build(self.root).returncode, 0)
        time.sleep(remote.READY_CACHE_SECONDS + 0.5)
        self.assertEqual(fetch(self.url + "/readyz")[0], 200)
        fresh = json.loads((await self.tool("search", {"query": "betaword"})).content[0].text)
        self.assertEqual(len(fresh["hits"]), 1)

    def test_readers_never_see_a_torn_index_while_it_is_republished(self):
        self.assertEqual(build(self.root).returncode, 0)
        stop, failures, builds = threading.Event(), [], []

        def publisher():
            while not stop.is_set():
                result = build(self.root)
                builds.append(result.returncode)
                if result.returncode:
                    failures.append(("build", result.stderr))
        thread = threading.Thread(target=publisher)
        thread.start()
        reads = 0
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline or reads < 20:
                result = search(self.root, "alphaword")
                reads += 1
                if result.returncode != 0 or len(json.loads(result.stdout)["hits"]) != 1:
                    failures.append(("read", result.returncode, result.stderr[:200]))
        finally:
            stop.set()
            thread.join()
        self.assertGreater(len(builds), 3, "the publisher must have swapped the index several times")
        self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
