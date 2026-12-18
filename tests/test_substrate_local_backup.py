"""The ``local`` Backup backend passes the shared contract and the CLIs reach it through the port (Kata abte)."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests.substrate_contract import BackupContract
from tools import backups, instance_backup
from tools.catalog import catalog_store as catalog
from tools.review_events import corrections, event_store as events
from tools.substrate import registry
from tools.substrate.errors import BackupFailure
from tools.substrate.local_backup import LocalBackup
from tools.substrate.ports import Backup


class LocalBackupContract(BackupContract, unittest.TestCase):
    def make_backend(self):
        return registry.backup("local")

    def prepare_instance(self, root):
        catalog.initialize(root)
        events.initialize(root)

    def corrupt(self, output):
        tarball = Path(str(output) + ".tar.gz")
        data = bytearray(tarball.read_bytes())
        data[len(data) // 2] ^= 0xFF
        tarball.write_bytes(bytes(data))


class LocalBackupSpecifics(unittest.TestCase):
    def setUp(self):
        self.backend = LocalBackup()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "instance"
        self.root.mkdir()
        catalog.initialize(self.root)
        self.out = Path(temp.name) / "out"
        self.out.mkdir()

    def test_the_local_backend_satisfies_the_backup_port(self):
        self.assertIsInstance(self.backend, Backup)
        self.assertEqual(self.backend.name, "local")

    def test_optional_stores_that_were_never_initialized_are_left_out_of_the_inventory(self):
        self.assertEqual(set(self.backend.inventory(self.root)), {"catalog", "review-events"})
        corrections.initialize(self.root)
        self.assertIn("claim-corrections", self.backend.inventory(self.root))

    def test_an_unknown_store_is_refused(self):
        with self.assertRaises(BackupFailure):
            self.backend.prune(self.root, store="nonsense")

    def test_the_failure_keeps_the_instance_backup_code_and_cause(self):
        self.backend.create(self.root, self.out / "b")
        with self.assertRaises(BackupFailure) as raised:
            self.backend.create(self.root, self.out / "b")
        self.assertEqual(raised.exception.code, "output-exists")
        self.assertIsInstance(raised.exception.__cause__, instance_backup.InstanceBackupError)

    def test_an_invalid_retention_is_a_failure_with_the_store_message(self):
        with mock.patch("tools.policy.backup_retention_days", side_effect=backups.BackupError("bad days")):
            with self.assertRaises(BackupFailure) as raised:
                self.backend.prune(self.root, store="catalog")
        self.assertEqual(str(raised.exception), "bad days")

    def test_an_unknown_backend_name_is_refused(self):
        with self.assertRaises(ValueError):
            registry.backup("nonexistent")


class CommandLinesUseThePort(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "instance"
        self.root.mkdir()
        catalog.initialize(self.root)
        self.out = Path(temp.name) / "out"
        self.out.mkdir()

    def run_main(self, module, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = module.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def test_backups_status_prints_the_port_inventory(self):
        expected = LocalBackup().inventory(self.root)
        with mock.patch.object(LocalBackup, "inventory", autospec=True, side_effect=LocalBackup.inventory) as spy:
            code, out, _ = self.run_main(backups, "status")
        self.assertEqual(code, 0)
        spy.assert_called_once()
        self.assertEqual(json.loads(out), {"command": "status", **expected})

    def test_backups_prune_passes_store_and_apply_to_the_port(self):
        with mock.patch.object(LocalBackup, "prune", autospec=True, side_effect=LocalBackup.prune) as spy:
            code, out, _ = self.run_main(backups, "prune", "--store", "catalog")
        self.assertEqual(code, 0)
        self.assertEqual(spy.call_args.kwargs, {"store": "catalog", "apply": False})
        self.assertEqual(set(json.loads(out)) - {"command"}, {"catalog"})

    def test_instance_backup_create_verify_inspect_work_through_the_port(self):
        prefix = self.out / "b"
        code, out, _ = self.run_main(instance_backup, "create", "--output", str(prefix))
        self.assertEqual((code, json.loads(out)["command"]), (0, "create"))
        code, out, _ = self.run_main(instance_backup, "verify", str(prefix))
        self.assertEqual((code, json.loads(out)["ok"]), (0, True))
        code, out, _ = self.run_main(instance_backup, "inspect", str(prefix))
        self.assertEqual((code, json.loads(out)["verified"]), (0, False))

    def test_verify_and_inspect_reach_the_port(self):
        prefix = self.out / "b"
        LocalBackup().create(self.root, prefix)
        for name in ("verify", "inspect"):
            with mock.patch.object(LocalBackup, name, autospec=True, side_effect=getattr(LocalBackup, name)) as spy:
                code, _, _ = self.run_main(instance_backup, name, str(prefix))
            self.assertEqual(code, 0)
            spy.assert_called_once()

    def test_a_refused_create_prints_the_coded_message_from_the_port(self):
        prefix = self.out / "b"
        self.run_main(instance_backup, "create", "--output", str(prefix))
        code, out, err = self.run_main(instance_backup, "create", "--output", str(prefix))
        self.assertEqual((code, out, err), (1, "", "instance-backup: output-exists\n"))

    def test_the_cli_reaches_create_through_the_port(self):
        with mock.patch.object(LocalBackup, "create", autospec=True,
                               side_effect=LocalBackup.create) as spy:
            code, _, _ = self.run_main(instance_backup, "create", "--output", str(self.out / "c"))
        self.assertEqual(code, 0)
        spy.assert_called_once()
