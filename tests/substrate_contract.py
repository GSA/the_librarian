"""Reusable contract tests for substrate ports (Kata abte).

A backend's test module mixes a contract class into ``unittest.TestCase`` and fills in the hooks::

    class LocalBackupContract(BackupContract, unittest.TestCase):
        def make_backend(self): ...
        def prepare_instance(self, root): ...
        def corrupt(self, output): ...

The contract classes are mixins, not test cases, so importing them here never runs them on their own.
Every case works in temporary workspaces that ``SubstrateContract`` creates and removes. No contract
reads source document text, and no case depends on a backend's file layout except through the hooks.
Sibling Katas add the contracts for the other ports next to ``BackupContract``.
"""
from pathlib import Path
import tempfile

from tools.substrate.errors import BackupFailure, OUTPUT_EXISTS, OUTPUT_INSIDE_INSTANCE


class SubstrateContract:
    """Temporary-workspace plumbing shared by every port contract."""

    def workspace(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name)

    def make_backend(self):
        raise NotImplementedError("a backend test supplies the port implementation")


class BackupContract(SubstrateContract):
    """Behavior every ``Backup`` backend must show. Hooks: ``prepare_instance`` and ``corrupt``."""

    def prepare_instance(self, root):
        """Initialize a small instance at ``root`` (an empty existing directory) with at least a catalog."""
        raise NotImplementedError

    def corrupt(self, output):
        """Damage the backup written at ``output`` so that ``verify`` must refuse it."""
        raise NotImplementedError

    def setUp(self):
        super().setUp()
        self.backend = self.make_backend()
        self.root = self.workspace() / "instance"
        self.root.mkdir()
        self.prepare_instance(self.root)
        self.output = self.workspace() / "backup"

    def test_a_created_backup_verifies_and_reports_its_stores(self):
        manifest = self.backend.create(self.root, self.output)
        names = {store["name"] for store in manifest["stores"]}
        self.assertIn("catalog", names)
        result = self.backend.verify(self.output)
        self.assertIs(result["ok"], True)
        self.assertEqual({store["name"] for store in result["stores"]}, names)
        self.assertIsInstance(result["searchable_restore_ready"], bool)
        self.assertIsInstance(result["archive_deletion_safe"], bool)

    def test_inspect_reports_the_created_stores_without_claiming_verification(self):
        manifest = self.backend.create(self.root, self.output)
        report = self.backend.inspect(self.output)
        self.assertIs(report["verified"], False)
        self.assertEqual(report["stores"], manifest["stores"])

    def test_verify_refuses_a_damaged_backup_with_a_coded_failure(self):
        self.backend.create(self.root, self.output)
        self.corrupt(self.output)
        with self.assertRaises(BackupFailure) as raised:
            self.backend.verify(self.output)
        self.assertTrue(raised.exception.code)

    def test_create_never_replaces_an_existing_backup(self):
        self.backend.create(self.root, self.output)
        with self.assertRaises(BackupFailure) as raised:
            self.backend.create(self.root, self.output)
        self.assertEqual(raised.exception.code, OUTPUT_EXISTS)
        self.assertIs(self.backend.verify(self.output)["ok"], True)

    def test_create_refuses_an_output_inside_the_instance(self):
        with self.assertRaises(BackupFailure) as raised:
            self.backend.create(self.root, self.root / "inside")
        self.assertEqual(raised.exception.code, OUTPUT_INSIDE_INSTANCE)

    def test_inventory_lists_every_initialized_store_with_its_snapshots(self):
        inventory = self.backend.inventory(self.root)
        self.assertIn("catalog", inventory)
        for report in inventory.values():
            self.assertGreaterEqual(report["snapshots"], 1)
            self.assertIn("total_bytes", report)

    def test_prune_changes_nothing_unless_applied(self):
        before = self.backend.inventory(self.root)
        report = self.backend.prune(self.root)
        self.assertIn("catalog", report)
        self.assertTrue(all(entry["applied"] is False for entry in report.values()))
        self.assertEqual(self.backend.inventory(self.root), before)

    def test_prune_of_one_store_reports_only_that_store(self):
        self.assertEqual(set(self.backend.prune(self.root, store="catalog")), {"catalog"})
