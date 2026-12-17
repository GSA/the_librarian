"""Docling lifecycle contracts using isolated temporary catalogs and stub inference."""

from copy import deepcopy
import hashlib
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
import os
import shutil
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
from tools.catalog import catalog_store as catalog
from tools.extraction import docling_adapter as adapter
from tools.extraction import docling_bridge as bridge


class DoclingBridgeSource(unittest.TestCase):
    """Source-policy and pinned-read contracts of the bridge that the active extractors share."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.raw = b"%PDF-1.7\nsynthetic structural test"
        self.path = self.root / "sources/input.pdf"
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(self.raw)
        records = [
            {"id": "S1", "kind": "source", "data": {"category": "artifact", "provenance": []}},
            {"id": "D1", "kind": "receipt", "data": {
                "source_ids": ["S1"], "artifact_id": "A-input", "provenance": []}},
            {"id": "A-input", "kind": "artifact", "data": {
                "path": "sources/input.pdf", "parent_id": None, "receipt_id": "D1",
                "role": "original", "audience": "source", "coverage": "pending-extraction",
                "reason": "Synthetic structural input.", "presence": "present",
                "sha256": hashlib.sha256(self.raw).hexdigest(), "hash_basis": "observed",
                "bytes": len(self.raw), "extraction": "pending", "handling_refs": [],
                "provenance": [],
            }},
        ]
        state = catalog.initialize(self.root)["state"]
        self.input = catalog.submit(self.root, records, actor="test-runner",
                                    request_id="register-input", expected_state=state["state_token"],
                                    reason="Synthetic Docling lifecycle test")

    def test_extension_and_format_disagreement_refuses(self):
        with self.assertRaisesRegex(bridge.BridgeError, "format disagrees"):
            bridge.source(self.root, "D1", "image")

    def test_excluded_policy_refuses_before_source_read(self):
        tightened = deepcopy(bridge.policy.for_root(self.root)[0])
        tightened["original_roots"] = []
        with (patch.object(bridge.policy, "load", return_value=(tightened, "tight")),
              patch.object(bridge, "_read_source") as read):
            with self.assertRaisesRegex(bridge.BridgeError, "outside configured"):
                bridge.source(self.root, "D1", "pdf")
            read.assert_not_called()

    def test_source_open_refuses_intermediate_directory_swapped_to_symlink(self):
        """Review 71: validation by pathname must not be defeated by a later directory swap."""
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "input.pdf").write_bytes(b"%PDF-1.7\noutside policy")
        target = self.root / "sources"
        moved = self.root / "sources-moved"
        target.rename(moved)
        target.symlink_to(outside, target_is_directory=True)
        # Simulate the swap completing after validation passed.
        with patch.object(bridge.catalog, "safe_path", side_effect=lambda p: Path(p)):
            with self.assertRaisesRegex(bridge.BridgeError, "without following links"):
                bridge._read_source(self.path)
        target.unlink()
        moved.rename(target)
        self.assertEqual(bridge._read_source(self.path), self.raw)

    def test_source_parent_replaced_during_read_is_refused(self):
        """Roborev 652: a parent directory renamed and replaced mid-read must be detected."""
        moved = self.root / "sources-moved"
        real_fdopen = bridge.os.fdopen

        class Swapping:
            def __init__(self, stream, swap):
                self.stream, self.swap = stream, swap
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                self.stream.close()
            def read(self, size):
                data = self.stream.read(size)
                self.swap()
                return data
            def fileno(self):
                return self.stream.fileno()

        def swap():
            (self.root / "sources").rename(moved)
            (self.root / "sources").mkdir()
            (self.root / "sources/input.pdf").write_bytes(b"%PDF-1.7\nreplacement")

        with patch.object(bridge.os, "fdopen",
                          side_effect=lambda fd, mode: Swapping(real_fdopen(fd, mode), swap)):
            with self.assertRaisesRegex(bridge.BridgeError, "path changed"):
                bridge._read_source(self.path)


class AdapterProcess(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.worker_before = adapter.WORKER.read_bytes()
        self.source = self.root / "sources/input.pdf"
        self.source.parent.mkdir()
        self.source.write_bytes(b"synthetic failure-side-effect sentinel")
        self.source_before = self.source.read_bytes()
        self.selection = self.root / "config/selection.json"
        self.selection.parent.mkdir()
        self.selection.write_text('{"sentinel":"unchanged"}\n')
        self.selection_before = self.selection.read_bytes()
        catalog.initialize(self.root)
        self.catalog_path = self.root / ".local/catalog/catalog.sqlite3"
        self.catalog_before = self.catalog_path.read_bytes()
        self.review = self.root / ".local/review-events"
        self.review_before = {}

    def tearDown(self):
        self.assertEqual(adapter.WORKER.read_bytes(), self.worker_before)
        self.assertEqual(self.source.read_bytes(), self.source_before)
        self.assertEqual(self.selection.read_bytes(), self.selection_before)
        self.assertEqual(self.catalog_path.read_bytes(), self.catalog_before)
        observed = {p.relative_to(self.review).as_posix(): p.read_bytes()
                    for p in self.review.rglob("*") if p.is_file()}
        self.assertEqual(observed, self.review_before)

    def test_isolated_worker_ignores_python_path_and_drains_large_stderr(self):
        shadow = self.root / "shadow"
        shadow.mkdir()
        (shadow / "sitecustomize.py").write_text("raise RuntimeError('startup injected')")
        (shadow / "shadow_probe.py").write_text("VALUE = 'injected'")
        worker = self.root / "worker.py"
        worker.write_text(
            "import importlib.util,json,os,sys\n"
            "assert importlib.util.find_spec('shadow_probe') is None\n"
            "assert 'PYTHONPATH' not in os.environ and 'LD_PRELOAD' not in os.environ\n"
            "os.write(2, b'x' * 2000000)\n"
            "with open(sys.argv[2], 'w') as f:\n"
            " json.dump({'schema':'docling-worker-result-v1','ok':True,'payload':{}}, f)\n"
            "os.chmod(sys.argv[2], 0o600)\n")
        worker.with_name("requirements-docling.txt").write_text("# fixture\n")
        popen = adapter.subprocess.Popen
        def launch(args, **kwargs):
            self.assertEqual(args[:2], ["unshare", "-Urn"])
            self.assertIn("-I", args)
            # Exercise the real interpreter/environment without requiring namespaces
            # for this generic subprocess fixture; real acceptance tests cover unshare.
            return popen(args[2:], **kwargs)
        with patch.dict(adapter.os.environ, {"PYTHONPATH": str(shadow),
                                             "LD_PRELOAD": "/invalid/injection.so"}), \
             patch.object(adapter, "WORKER", worker), \
             patch.object(adapter.subprocess, "Popen", side_effect=launch):
            payload, _ = adapter._operation("inspect", self.root, Path(sys.executable))
        self.assertEqual(payload, {})

    def test_successful_worker_cannot_leave_quiet_child_running(self):
        worker = self.root / "worker.py"
        marker = self.root / "child.pid"
        worker.write_text(
            "import json,os,signal,subprocess,sys\n"
            "child=subprocess.Popen([sys.executable,'-c',"
            "'import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(60)'])\n"
            f"open({str(marker)!r},'w').write(str(child.pid))\n"
            "with open(sys.argv[2],'w') as f:\n"
            " json.dump({'schema':'docling-worker-result-v1','ok':True,'payload':{}},f)\n"
            "os.chmod(sys.argv[2],0o600)\n")
        worker.with_name("requirements-docling.txt").write_text("# fixture\n")
        popen = adapter.subprocess.Popen
        child_pid = None
        try:
            with patch.object(adapter, "WORKER", worker), \
                 patch.object(adapter.subprocess, "Popen",
                              side_effect=lambda args, **kwargs: popen(args[2:], **kwargs)):
                payload, _ = adapter._operation("inspect", self.root, Path(sys.executable))
            child_pid = int(marker.read_text())
            self.assertEqual(payload, {})
            # Linux may retain a zombie until init reaps it; it must not execute.
            import time
            deadline = time.monotonic() + 3
            status = Path(f"/proc/{child_pid}/stat")
            while status.exists() and status.read_text().split(") ", 1)[1][0] != "Z":
                self.assertLess(time.monotonic(), deadline, "worker child is still running")
                time.sleep(0.01)
        finally:
            if marker.exists():
                child_pid = int(marker.read_text())
                try:
                    adapter.os.kill(child_pid, adapter.signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def stub_worker(self, body):
        worker = self.root / "worker.py"
        worker.write_text(
            "import json,os,sys\n"
            "job=json.load(open(sys.argv[1]))\n" + body +
            "with open(sys.argv[2],'w') as f:\n"
            " json.dump({'schema':'docling-worker-result-v1','ok':True,'payload':payload},f)\n"
            "os.chmod(sys.argv[2],0o600)\n")
        worker.with_name("requirements-docling.txt").write_text("# fixture\n")
        return worker

    def assets_tree(self):
        assets = self.root / "assets"
        (assets / "nested").mkdir(parents=True)
        (assets / "weights.bin").write_bytes(b"pinned weights")
        (assets / "nested" / "config.json").write_bytes(b"{}")
        return assets

    def run_convert(self, worker, assets, operation="convert"):
        popen = adapter.subprocess.Popen
        with patch.object(adapter, "WORKER", worker), \
             patch.object(adapter.subprocess, "Popen",
                          side_effect=lambda args, **kwargs: popen(args[2:], **kwargs)):
            return adapter._operation(operation, assets, Path(sys.executable), source=b"x",
                                      name="x.png", format_name="image")[0]

    def test_conversion_reads_a_private_copy_that_later_swaps_cannot_change(self):
        """Review 56: the shared asset tree can be swapped (and restored) during inference
        without the worker ever seeing different bytes."""
        assets = self.assets_tree()
        worker = self.stub_worker(
            "import stat\n"
            "root=job['artifacts_path']\n"
            f"assets={str(assets)!r}\n"
            "before=open(root+'/weights.bin','rb').read()\n"
            "original=open(assets+'/weights.bin','rb').read()\n"
            "open(assets+'/weights.bin','wb').write(b'substituted')\n"
            "mid=open(root+'/weights.bin','rb').read()\n"
            "open(assets+'/weights.bin','wb').write(original)\n"
            "payload={'root':root,'before':before.decode(),'mid':mid.decode(),"
            "'nested':open(root+'/nested/config.json').read(),"
            "'file_mode':stat.S_IMODE(os.stat(root+'/weights.bin').st_mode),"
            "'dir_mode':stat.S_IMODE(os.stat(root).st_mode),'shared':assets}\n")
        payload = self.run_convert(worker, assets)
        self.assertEqual((payload["before"], payload["mid"]), ("pinned weights",) * 2)
        self.assertEqual(payload["nested"], "{}")
        self.assertNotEqual(payload["root"], str(assets))
        self.assertEqual((payload["file_mode"], payload["dir_mode"]), (0o400, 0o700))
        self.assertFalse(Path(payload["root"]).exists(), "private copy outlives the operation")
        self.assertEqual((assets / "weights.bin").read_bytes(), b"pinned weights")

    def test_inspection_reports_the_shared_tree_without_copying(self):
        assets = self.assets_tree()
        worker = self.stub_worker("payload={'root':job['artifacts_path']}\n")
        self.assertEqual(self.run_convert(worker, assets, "inspect"), {"root": str(assets)})

    def test_private_copy_refuses_links_and_nonregular_assets(self):
        for kind in ("file_link", "dir_link", "fifo"):
            with self.subTest(kind=kind):
                assets = self.assets_tree()
                outside = self.root / "outside"
                outside.mkdir(exist_ok=True)
                (outside / "secret").write_bytes(b"secret")
                if kind == "file_link":
                    (assets / "evil").symlink_to(outside / "secret")
                elif kind == "dir_link":
                    (assets / "evil").symlink_to(outside, target_is_directory=True)
                else:
                    os.mkfifo(assets / "evil")
                worker = self.stub_worker("payload={}\n")
                with self.assertRaises(adapter.AdapterError) as raised:
                    self.run_convert(worker, assets)
                self.assertIn(raised.exception.code, ("unsafe_assets", "mutation"))
                shutil.rmtree(assets)
                shutil.rmtree(outside)

    def test_symlinked_ancestor_of_the_asset_root_is_refused_by_convert(self):
        """roborev 850: the copy must not weaken the worker's rule against linked path chains."""
        assets = self.assets_tree()
        link = self.root / "model-link"
        link.symlink_to(self.root, target_is_directory=True)
        worker = self.stub_worker("payload={}\n")
        with self.assertRaises(adapter.AdapterError) as raised:
            self.run_convert(worker, link / "assets")
        self.assertEqual(raised.exception.code, "unsafe_assets")
        self.assertEqual(self.run_convert(worker, assets), {})

    def test_concurrent_conversions_get_distinct_private_copies(self):
        from concurrent.futures import ThreadPoolExecutor
        assets = self.assets_tree()
        worker = self.stub_worker(
            "import time\n"
            "root=job['artifacts_path']\n"
            "time.sleep(0.3)\n"
            "payload={'root':root,'bytes':open(root+'/weights.bin').read()}\n")
        popen = adapter.subprocess.Popen
        # Patch once, outside the threads: the patches themselves are not thread-safe.
        with patch.object(adapter, "WORKER", worker), \
             patch.object(adapter.subprocess, "Popen",
                          side_effect=lambda args, **kwargs: popen(args[2:], **kwargs)), \
             ThreadPoolExecutor(max_workers=3) as pool:
            payloads = list(pool.map(lambda _: adapter._operation(
                "convert", assets, Path(sys.executable), source=b"x", name="x.png",
                format_name="image")[0], range(3)))
        self.assertEqual(len({p["root"] for p in payloads}), 3)
        self.assertEqual({p["bytes"] for p in payloads}, {"pinned weights"})

    def test_mutated_interpreter_is_terminated(self):
        identity = adapter._executable_identity(Path(sys.executable))
        with patch.object(adapter, "_executable_identity", side_effect=[identity, ("changed",)]), \
             patch.object(adapter.subprocess, "Popen") as popen, \
             patch.object(adapter, "_terminate_group") as terminate:
            with self.assertRaisesRegex(adapter.AdapterError, "interpreter changed"):
                adapter._operation("inspect", self.root, Path(sys.executable))
            terminate.assert_called_once_with(popen.return_value)

    def test_result_replacement_during_open_is_refused(self):
        path = self.root / "result.json"
        path.write_bytes(b"{}")
        path.chmod(0o600)
        real_open = adapter.os.open
        def replace(name, flags):
            path.unlink()
            path.write_bytes(b"{\"changed\":true}")
            path.chmod(0o600)
            return real_open(name, flags)
        with patch.object(adapter.os, "open", side_effect=replace):
            with self.assertRaisesRegex(adapter.AdapterError, "changed while opening"):
                adapter._read_result(path)

    def test_missing_optional_dependency_refuses(self):
        with self.assertRaises(adapter.AdapterError) as raised:
            adapter._validate_executable(ROOT / "missing-docling-python")
        self.assertEqual(raised.exception.code, "missing_dependency")

    def test_worker_error_code_is_preserved(self):
        with patch.object(adapter, "_validate_executable", return_value=Path(sys.executable)), \
             patch.object(adapter.subprocess, "Popen") as popen:
            process = popen.return_value
            process.pid = 2147483647
            process.wait.return_value = 1
            process.returncode = 1

            def write_result(*args, **kwargs):
                result = Path(popen.call_args.args[0][-1])
                result.write_bytes(adapter.canonical_bytes({
                    "schema": "docling-worker-result-v1", "ok": False,
                    "error": {"code": "missing_assets", "message": "provision pinned assets"},
                }))
                result.chmod(0o600)
                return 1
            process.wait.side_effect = write_result
            with self.assertRaises(adapter.AdapterError) as raised:
                adapter._operation("inspect", ROOT, Path(sys.executable))
        self.assertEqual(raised.exception.code, "missing_assets")

    def test_invalid_assets_error_is_preserved(self):
        envelope = {"schema": "docling-worker-result-v1", "ok": False,
                    "error": {"code": "invalid_assets", "message": "invalid pinned asset"}}
        with patch.object(adapter, "_validate_executable", return_value=Path(sys.executable)), \
             patch.object(adapter.subprocess, "Popen") as popen:
            process = popen.return_value
            process.pid = 2147483647
            process.returncode = 1

            def write_result(*args, **kwargs):
                result = Path(popen.call_args.args[0][-1])
                result.write_bytes(adapter.canonical_bytes(envelope))
                result.chmod(0o600)
                return 1
            process.wait.side_effect = write_result
            with self.assertRaises(adapter.AdapterError) as raised:
                adapter._operation("inspect", ROOT, Path(sys.executable))
        self.assertEqual(raised.exception.code, "invalid_assets")

    def test_namespace_launch_failure_is_actionable(self):
        with patch.object(adapter, "_validate_executable", return_value=Path(sys.executable)), \
             patch.object(adapter.subprocess, "Popen", side_effect=PermissionError("unshare")):
            with self.assertRaises(adapter.AdapterError) as raised:
                adapter._operation("inspect", ROOT, Path(sys.executable))
        self.assertEqual(raised.exception.code, "isolation_unavailable")

    def test_worker_failure_without_result_refuses(self):
        with patch.object(adapter, "_validate_executable", return_value=Path(sys.executable)), \
             patch.object(adapter.subprocess, "Popen") as popen:
            popen.return_value.pid = 2147483647
            popen.return_value.wait.return_value = 1
            popen.return_value.returncode = 1
            with self.assertRaises(adapter.AdapterError) as raised:
                adapter._operation("inspect", ROOT, Path(sys.executable))
        self.assertEqual(raised.exception.code, "worker_failed")

    def test_diagnostic_collector_drains_large_stream_without_disk_storage(self):
        with adapter._DiagnosticCollector(1024) as collector:
            process = adapter.subprocess.Popen(
                [sys.executable, "-c", "import os; os.write(2, b'x' * 2000000 + b'END')"],
                stderr=collector.stream, stdout=adapter.subprocess.DEVNULL)
            process.wait(timeout=10)
        self.assertEqual(len(collector.tail), 1024)
        self.assertTrue(collector.tail.endswith(b"END"))
        self.assertLessEqual(collector.peak_bytes, 1024)
        self.assertFalse(collector.thread.is_alive())

    def test_bounded_diagnostic_and_output_limit(self):
        with patch.object(adapter, "_validate_executable", return_value=Path(sys.executable)), \
             patch.object(adapter, "MAX_DIAGNOSTIC", 16), \
             patch.object(adapter.subprocess, "Popen") as popen:
            process = popen.return_value
            process.pid = 2147483647
            process.returncode = 1

            def diagnostic(*args, **kwargs):
                popen.call_args.kwargs["stderr"].write(b"x" * 100)
                popen.call_args.kwargs["stderr"].flush()
                return 1
            process.wait.side_effect = diagnostic
            with self.assertRaises(adapter.AdapterError) as raised:
                adapter._operation("inspect", ROOT, Path(sys.executable))
        self.assertLessEqual(str(raised.exception).count("x"), 16)

        with patch.object(adapter, "_validate_executable", return_value=Path(sys.executable)), \
             patch.object(adapter, "MAX_RESULT", 10), \
             patch.object(adapter.subprocess, "Popen") as popen:
            process = popen.return_value
            process.pid = 2147483647
            process.returncode = 0

            def oversized(*args, **kwargs):
                Path(popen.call_args.args[0][-1]).write_bytes(b"x" * 11)
                Path(popen.call_args.args[0][-1]).chmod(0o600)
                return 0
            process.wait.side_effect = oversized
            with self.assertRaises(adapter.AdapterError) as raised:
                adapter._operation("inspect", ROOT, Path(sys.executable))
        self.assertEqual(raised.exception.code, "output_limit")

    def test_timeout_terminates_only_worker_group(self):
        with patch.object(adapter, "_validate_executable", return_value=Path(sys.executable)), \
             patch.object(adapter.subprocess, "Popen") as popen, \
             patch.object(adapter, "_terminate_group") as terminate:
            process = popen.return_value
            process.pid = 2147483647
            process.wait.side_effect = adapter.subprocess.TimeoutExpired("worker", 1)
            process.pid = 12345
            with self.assertRaises(adapter.AdapterError) as raised:
                adapter._operation("inspect", ROOT, Path(sys.executable))
        self.assertEqual(raised.exception.code, "timeout")
        terminate.assert_called_once_with(process)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])

    def test_inspect_accepts_worker_runtime_schema(self):
        report = {"schema": "docling-runtime-v1", "profile": {},
                  "runtime": {}, "assets": {}}
        with patch.object(adapter, "_operation", return_value=(report, "a" * 64)):
            self.assertEqual(adapter.inspect(ROOT, Path(sys.executable)), report)

    def test_invalid_success_exit_combination_refuses(self):
        with patch.object(adapter, "_validate_executable", return_value=Path(sys.executable)), \
             patch.object(adapter.subprocess, "Popen") as popen:
            process = popen.return_value
            process.pid = 2147483647
            process.returncode = 1

            def write_result(*args, **kwargs):
                result = Path(popen.call_args.args[0][-1])
                result.write_bytes(adapter.canonical_bytes({
                    "schema": "docling-worker-result-v1", "ok": True,
                    "payload": {"profile": {}, "runtime": {}, "assets": {}},
                }))
                result.chmod(0o600)
                return 1
            process.wait.side_effect = write_result
            with self.assertRaises(adapter.AdapterError) as raised:
                adapter._operation("inspect", ROOT, Path(sys.executable))
        self.assertEqual(raised.exception.code, "invalid_result")


class WorkerRequirements(unittest.TestCase):
    def test_lock_pins_every_direct_constraint_in_worker_format(self):
        def pins(name):
            text = (ROOT / "tools/extraction" / name).read_text()
            lines = [line for line in text.splitlines() if line and not line.startswith("#")]
            for line in lines:
                self.assertRegex(line, r"^[A-Za-z0-9._-]+(\[[a-z0-9,-]+\])?==[^=\s]+$")
            return {line.split("==")[0].split("[")[0].lower(): line.split("==")[1]
                    for line in lines}
        lock = pins("requirements-docling.txt")
        for name, version in pins("requirements-docling.in").items():
            self.assertEqual(lock.get(name), version, name)


class LimitContract(unittest.TestCase):
    """The worker stays self-contained, so the parent's mirrored limits are pinned here."""

    def test_parent_limits_match_worker_and_readme(self):
        from tools.extraction import extract
        spec = importlib.util.spec_from_file_location(
            "docling_worker_limits", ROOT / "tools/extraction/docling_worker.py")
        worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker)
        limits, mib = worker.LIMITS, 1024 * 1024
        self.assertEqual(bridge.MAX_SOURCE, limits["source_bytes"])
        self.assertEqual(adapter.MAX_RESULT, limits["result_bytes"])
        self.assertEqual(adapter.MAX_DIAGNOSTIC, limits["diagnostic_bytes"])
        self.assertEqual(adapter.WALL_SECONDS, limits["wall_seconds"])
        self.assertLess(extract.MAX_SOURCE, bridge.MAX_SOURCE)
        readme = " ".join((ROOT / "tools/extraction/README.md").read_text().split())
        documented = (
            f"Docling source limit is {limits['source_bytes'] // mib} MiB; "
            f"PDFs allow at most {limits['pdf_pages']} pages and "
            f"{limits['page_pixels']:,} pixels per page. Worker and final results are "
            f"limited to {limits['result_bytes'] // mib} MiB, diagnostics to "
            f"{limits['diagnostic_bytes'] // 1024} KiB, address space to "
            f"{limits['address_space_bytes'] // 1024 ** 3} GiB, and wall time to "
            f"{limits['wall_seconds']} seconds.",
            f"their source limit is lower: {extract.MAX_SOURCE // mib} MiB, with "
            f"renditions limited to {extract.MAX_EXPANDED // mib} MiB.")
        for sentence in documented:
            self.assertIn(sentence, readme)


if __name__ == "__main__":
    unittest.main()
