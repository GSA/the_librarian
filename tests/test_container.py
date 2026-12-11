"""Container entrypoint: volume bootstrap, permissions, toolkit pinning, worker lock and the read-only reader."""

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.support import ROOT
from tools import container, package, policy


def entry(root, *arguments, config=None, env=None):
    return subprocess.run(
        [sys.executable, "-B", "-m", "tools.container", "--instance-root", str(root),
         "--config-dir", str(config or root.parent / "no-config"), *arguments],
        cwd=ROOT, capture_output=True, text=True, env=dict(os.environ, **(env or {})), timeout=300)


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


class Bootstrap(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.root = self.base / "volume"
        self.config = self.base / "config"
        self.config.mkdir()
        (self.config / "selection.local.json").write_text('{"schema_version":1,"audience":"authorized-local",'
                                                          '"documents":[],"context_rules":{},"renditions":[]}')
        (self.config / "notes.txt").write_text("not a config file")

    def test_an_empty_volume_becomes_a_private_initialized_instance(self):
        result = entry(self.root, "bootstrap", config=self.config)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["initialized_now"])
        self.assertEqual(mode(self.root), 0o700)
        self.assertEqual(mode(self.root / "config/selection.local.json"), 0o600)
        self.assertEqual(mode(self.root / "config/policy.local.json"), 0o600)
        self.assertFalse((self.root / "config/notes.txt").exists())
        roots = policy.validate_instance_roots(self.root)
        self.assertEqual(roots["context_index_db"], ".local/context_index/index.sqlite3")
        for name in ("catalog_home", "review_events_home", "intake_home"):
            self.assertEqual(mode(self.root / roots[name]), 0o700, name)
        self.assertTrue((self.root / roots["intake_home"] / "intake.sqlite3").is_file())
        self.assertTrue((self.root / roots["context_index_db"]).is_file())
        self.assertEqual(mode(self.root / policy.INSTANCE_FILE), 0o600)

    def test_bootstrap_is_idempotent_and_keeps_existing_data(self):
        entry(self.root, "bootstrap", config=self.config)
        marker = self.root / ".local/catalog/catalog.sqlite3"
        before = marker.read_bytes()
        instance = (self.root / policy.INSTANCE_FILE).read_bytes()
        again = json.loads(entry(self.root, "bootstrap", config=self.config).stdout)
        self.assertFalse(again["initialized_now"])
        self.assertEqual((again["toolkit_files_written"], again["config_files_written"]), (0, []))
        self.assertEqual(marker.read_bytes(), before)
        self.assertEqual((self.root / policy.INSTANCE_FILE).read_bytes(), instance)

    def test_a_changed_mounted_config_is_copied_and_a_new_layout_is_never_imposed_later(self):
        entry(self.root, "bootstrap", config=self.config)
        (self.config / "selection.local.json").write_text('{"schema_version":1,"audience":"x"}')
        (self.config / "policy.local.json").write_text('{"backup_retention_days": 3}')
        report = json.loads(entry(self.root, "bootstrap", config=self.config).stdout)
        self.assertEqual(sorted(report["config_files_written"]), ["policy.local.json", "selection.local.json"])
        self.assertIn("audience", (self.root / "config/selection.local.json").read_text())

    def test_invalid_config_and_wrong_owner_or_mode_are_handled(self):
        (self.config / "bad.local.json").write_text("{not json")
        result = entry(self.root, "bootstrap", config=self.config)
        self.assertEqual(result.returncode, 2)
        self.assertIn("not valid JSON", result.stderr)
        (self.config / "bad.local.json").unlink()
        shutil.rmtree(self.root, ignore_errors=True)
        self.root.mkdir(mode=0o755)
        self.root.chmod(0o755)
        self.assertEqual(entry(self.root, "bootstrap", config=self.config).returncode, 0)
        self.assertEqual(mode(self.root), 0o700, "a loose volume root is tightened")

    def test_a_symlinked_config_target_is_refused(self):
        entry(self.root, "bootstrap", config=self.config)
        target = self.root / "config/selection.local.json"
        target.unlink()
        target.symlink_to(self.base / "elsewhere")
        result = entry(self.root, "bootstrap", config=self.config)
        self.assertEqual(result.returncode, 2)
        self.assertIn("non-regular", result.stderr)

    def test_toolkit_on_the_volume_must_match_the_image(self):
        entry(self.root, "bootstrap", config=self.config)
        self.assertEqual(entry(self.root, "verify-toolkit").returncode, 0)
        edited = self.root / "tools/policy.py"
        edited.write_text(edited.read_text() + "\n# drift\n")
        result = entry(self.root, "verify-toolkit")
        self.assertEqual(result.returncode, container.EX_MISMATCH, result.stderr)
        self.assertEqual(entry(self.root, "bootstrap", config=self.config).returncode, 0)
        self.assertEqual(entry(self.root, "verify-toolkit").returncode, 0, "bootstrap restores the image's toolkit")

    def test_commands_refuse_an_uninitialized_volume(self):
        self.root.mkdir(mode=0o700)
        for command in ("verify-toolkit", "audit"):
            result = entry(self.root, command)
            self.assertEqual(result.returncode, 2, command)
            self.assertIn("bootstrap", result.stderr)

    def test_toolkit_files_are_the_release_manifest_and_carry_no_deployment_data(self):
        entry(self.root, "bootstrap", config=self.config)
        found = {p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file()}
        seeded = {name for name in found if not name.startswith(".local/") and ".local." not in name
                  and "__pycache__" not in name}
        self.assertEqual(seeded, set(package.load_release_manifest(ROOT)))


class Workers(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / "volume"
        self.assertEqual(entry(self.root, "bootstrap").returncode, 0)

    def test_audit_job_records_integrity_and_audits_every_store(self):
        result = entry(self.root, "audit")
        self.assertEqual(result.returncode, 0, result.stderr)
        steps = json.loads(result.stdout)["steps"]
        self.assertEqual([(s["step"], s["exit"]) for s in steps], [("integrity-audit", 0), ("store-audit", 0)])
        # The catalog's receipt is written on every SQLite build; the review-event receipt needs sqlite_dbpage.
        self.assertTrue((self.root / ".local/catalog/.local/read-validation.json").is_file())

    def test_a_second_worker_is_refused_while_the_first_runs(self):
        descriptor = container.worker_lock(self.root)
        self.addCleanup(os.close, descriptor)
        result = entry(self.root, "audit")
        self.assertEqual(result.returncode, container.EX_BUSY, result.stderr)
        self.assertIn("Another intake worker", result.stderr)

    def test_intake_requires_its_inputs_before_touching_anything(self):
        result = entry(self.root, "intake")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--inbox", result.stderr)
        result = entry(self.root, "intake", "--inbox", str(self.root), "--system", "s", "--actor", "a",
                       "--model", "m", "--models-config", "/nonexistent", "--context", "documents/x.md")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Standing policy is missing", result.stderr)

    def test_intake_environment_defaults_follow_the_handoff_layout(self):
        argv = container.parser().parse_args(["intake"])
        with mock.patch.dict(os.environ, {"LIBRARIAN_PROFILE": "acme"}):
            argv = container.parser().parse_args(["intake"])
        self.assertEqual(argv.inbox, Path("/mnt/intake-handoff/acme/cohort-inbox"))
        self.assertEqual(argv.system, "acme")

    def test_steps_stop_on_error_but_continue_after_findings(self):
        calls = []

        def fake(codes):
            queue = list(codes)

            def runner(root, module, *arguments, check=True):
                calls.append(module)
                return mock.Mock(returncode=queue.pop(0))
            return runner
        steps = [("a", ["m1"]), ("b", ["m2"]), ("c", ["m3"])]
        for killed in (-9, -15, 137, 127):
            calls.clear()
            report = container.run_steps(self.root, steps, fake([0, killed, 0]))
            self.assertEqual((report["exit"], calls), (2, ["m1", "m2"]), killed)
            self.assertEqual(report["steps"][-1], {"step": "b", "exit": killed})
        self.assertEqual(container.run_steps(self.root, steps, fake([0, 1, 0]))["exit"], 1)
        calls.clear()
        report = container.run_steps(self.root, steps, fake([0, 2, 0]))
        self.assertEqual((report["exit"], calls), (2, ["m1", "m2"]))

    def test_intake_pipeline_order_and_the_index_path(self):
        args = container.parser().parse_args([
            "intake", "--inbox", "/in", "--system", "s", "--actor", "a", "--model", "m",
            "--models-config", "/m.json", "--context", "documents/x.md#y"])
        steps = container.intake_steps(self.root, args, ["--concurrency", "2"])
        self.assertEqual([name for name, _ in steps], ["qualify", "publish", "integrity-audit", "store-audit"])
        qualify = steps[0][1]
        self.assertEqual(qualify[qualify.index("--index") + 1], ".local/context_index/index.sqlite3")
        self.assertEqual(qualify[-2:], ["--concurrency", "2"])
        self.assertIn("--record", steps[2][1])


class ServeArguments(unittest.TestCase):
    def test_mcp_arguments_come_from_the_environment_and_never_enable_writes(self):
        args = container.parser().parse_args(["mcp"])
        env = {"LIBRARIAN_MCP_TOKEN_FILES": "/run/a /run/b", "LIBRARIAN_MCP_PROXY_HEADER": "X-User"}
        with mock.patch.dict(os.environ, env):
            argv = container.serve_arguments(Path("/var/lib/librarian"), args, [])
        self.assertEqual(argv[:3], ["-m", "the_librarian_mcp.server", "--root"])
        self.assertEqual(argv.count("--bearer-token-file"), 2)
        self.assertIn("--proxy-auth-header", argv)
        with mock.patch.dict(os.environ, {"LIBRARIAN_MCP_TOKEN_ENVS": "LIBRARIAN_TOKEN"}):
            argv = container.serve_arguments(Path("/var/lib/librarian"), args, [])
        self.assertEqual(argv[argv.index("--bearer-token-env") + 1], "LIBRARIAN_TOKEN")
        self.assertNotIn("--learning-writes", argv)
        self.assertEqual(argv[argv.index("--host") + 1], "0.0.0.0")


if __name__ == "__main__":
    unittest.main()


class Deployment(unittest.TestCase):
    """The image and example definitions keep their promises: non-root, no baked data, read-only reader."""

    def setUp(self):
        if not (ROOT / "Containerfile").is_file():
            self.skipTest("a packaged kit carries the toolkit, not the container build files")

    def containerfile(self):
        return (ROOT / "Containerfile").read_text()

    def test_image_runs_as_a_numeric_non_root_user_and_bakes_in_no_instance_data(self):
        text = self.containerfile()
        self.assertIn("ARG LIBRARIAN_UID=10001", text)
        self.assertGreaterEqual(text.count("USER ${LIBRARIAN_UID}:${LIBRARIAN_GID}"), 2)
        self.assertNotRegex(text, r"(?m)^COPY .*\.local\.json")
        self.assertIn("python -m tools.package", text, "only the release allowlist enters the image")
        ignored = (ROOT / ".dockerignore").read_text().split()
        for pattern in (".local", "**/*.local.json", "**/*.sqlite3*", "documents", "sources", ".env"):
            self.assertIn(pattern, ignored)

    def test_ecs_definitions_mount_the_reader_volume_read_only_and_the_handoff_read_only(self):
        families = {d["family"]: d for d in json.loads((ROOT / "deploy/ecs.json").read_text())["taskDefinitions"]}
        for family, definition in families.items():
            container_definition = definition["containerDefinitions"][0]
            self.assertEqual(container_definition["user"], "10001:10001")
            self.assertTrue(container_definition["readonlyRootFilesystem"])
        intake_env = {e["name"]: e["value"] for e in families["librarian-intake"]["containerDefinitions"][0]["environment"]}
        intake_mounts = [m["containerPath"] for m in families["librarian-intake"]["containerDefinitions"][0]["mountPoints"]]
        self.assertTrue(any(intake_env["LIBRARIAN_MODELS_CONFIG"].startswith(path + "/") for path in intake_mounts),
                        "the provider file must come from a mounted path")
        mounts = {m["sourceVolume"]: m for m in families["librarian-mcp"]["containerDefinitions"][0]["mountPoints"]}
        self.assertTrue(mounts["instance"]["readOnly"])
        intake = {m["sourceVolume"]: m for m in families["librarian-intake"]["containerDefinitions"][0]["mountPoints"]}
        self.assertTrue(intake["handoff"]["readOnly"])
        self.assertFalse(intake["instance"]["readOnly"])

    def test_example_definitions_declare_the_same_layout_the_entrypoint_expects(self):
        for name in ("compose.yaml", "kubernetes.yaml"):
            text = (ROOT / "deploy" / name).read_text()
            self.assertIn("/var/lib/librarian", text, name)
            self.assertIn("/mnt/intake-handoff", text, name)
            self.assertIn("10001", text, name)
        compose = (ROOT / "deploy/compose.yaml").read_text()
        self.assertIn("intake-handoff:/mnt/intake-handoff:ro", compose)
        self.assertIn("librarian-data:/var/lib/librarian:ro", compose)
        self.assertEqual(container.DEFAULT_INSTANCE, "/var/lib/librarian")
        self.assertEqual(container.HANDOFF, "/mnt/intake-handoff")
        kubernetes = (ROOT / "deploy/kubernetes.yaml").read_text()
        self.assertNotIn("fsGroup: ", kubernetes.replace("no fsGroup", "").replace("fsGroup\n", ""))
        self.assertIn("librarian-volume-init", kubernetes)
        self.assertIn("path: /readyz", kubernetes)
        self.assertIn("concurrencyPolicy: Forbid", kubernetes)
