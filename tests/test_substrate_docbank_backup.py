"""The ``docbank`` Backup backend against a scratch API-only daemon (Kata r40f): vault in docbank, stores local.

Skipped with a clear reason when no docbank binary is available. Every byte is synthetic and every directory and
daemon is private to the test. The shared contract runs unchanged; the specifics cover the split, its refusals and
the restore drill."""
import json
from pathlib import Path
import tarfile
import unittest

from tests import docbank_backup_eval as split, docbank_daemon
from tests.substrate_contract import BackupContract
from tools import instance_backup
from tools.catalog import catalog_store as catalog
from tools.catalog.contracts import now
from tools.context_index import integrity
from tools.review_events import event_store as events
from tools.substrate import identity_map, registry
from tools.substrate.errors import BackupFailure
from tools.substrate.ports import Backup


@unittest.skipUnless(docbank_daemon.binary(), docbank_daemon.SKIP)
class DaemonCase(unittest.TestCase):
    def daemon(self, **options):
        daemon = docbank_daemon.Daemon(**options)
        self.addCleanup(daemon.stop)
        return daemon

    def scratch(self):
        import tempfile
        directory = tempfile.TemporaryDirectory(prefix="librarian-split-test-")
        self.addCleanup(directory.cleanup)
        return Path(directory.name)


class DocbankBackupContract(BackupContract, DaemonCase):
    def make_backend(self):
        daemon = self.daemon()
        backend = registry.backup("docbank", url=daemon.url, api_key=daemon.key, repo=str(self.scratch() / "repo"))
        backend.ensure_repository()
        backend.snapshot()  # an inventory lists the repository's snapshots
        return backend

    def prepare_instance(self, root):
        catalog.initialize(root)
        events.initialize(root)

    def corrupt(self, output):
        tarball = Path(str(output) + ".tar.gz")
        data = bytearray(tarball.read_bytes())
        data[len(data) // 2] ^= 0xFF
        tarball.write_bytes(bytes(data))


class SplitCase(DaemonCase):
    """An instance whose originals are bound to a scratch daemon, and a backend over both."""

    def setUp(self):
        self.base = self.scratch()
        self.root, outside = split.build(self.base / "source")
        events.initialize(self.root)
        self.daemon_ = self.daemon()
        self.bank = registry.document_store("docbank", root=self.root, url=self.daemon_.url, api_key=self.daemon_.key)
        self.originals = split.populate(self.root, outside, self.bank, count=3)
        self.repo = self.base / "repo"
        self.backend = registry.backup("docbank", root=self.root, url=self.daemon_.url, api_key=self.daemon_.key,
                                       repo=str(self.repo))
        (self.base / "out").mkdir()
        self.prefix = self.base / "out" / "b"


class SplitTests(SplitCase):
    def test_it_satisfies_the_port_and_is_registered(self):
        self.assertIsInstance(self.backend, Backup)
        self.assertEqual(self.backend.name, "docbank")
        self.assertEqual(registry.BACKENDS["backup"], {"local", "docbank"})

    def test_the_originals_the_vault_holds_are_named_not_copied_and_the_stores_are_kept(self):
        manifest = self.backend.create(self.root, self.prefix)
        with tarfile.open(str(self.prefix) + ".tar.gz") as tar:
            names = tar.getnames()
        self.assertFalse([n for n in names if n.endswith(".txt")])
        self.assertIn(".local/catalog/catalog.sqlite3", names)
        self.assertEqual((manifest["schema"], manifest["excluded"]["vault_files"]),
                         (instance_backup.SCHEMA_VAULT, 3))
        self.assertEqual(manifest["vault"]["files"], 3)
        self.assertIs(manifest["readiness"]["vault_required"], True)
        self.assertNotIn("sources/intake", json.dumps(manifest["vault"]))  # the manifest names no file

    def test_verify_checks_the_archive_and_re_verifies_the_vault_snapshot(self):
        manifest = self.backend.create(self.root, self.prefix)
        result = self.backend.verify(self.prefix)
        self.assertIs(result["ok"], True)
        self.assertEqual(result["vault"]["snapshot_id"], manifest["vault"]["snapshot_id"])
        self.assertEqual(result["vault"]["verified"]["problems"], 0)

    def test_the_default_backup_is_unchanged(self):
        manifest = registry.backup("local").create(self.root, self.base / "out" / "plain")
        self.assertEqual(manifest["schema"], instance_backup.SCHEMA)
        self.assertNotIn("vault", manifest)
        self.assertEqual(manifest["sections"]["sources"]["files"], 6)
        self.assertNotIn("vault_files", manifest["excluded"])

    def test_a_refused_output_never_touches_the_vault(self):
        with self.assertRaises(BackupFailure) as raised:
            self.backend.create(self.root, self.root / "inside")
        self.assertEqual(raised.exception.code, "output-inside-instance")
        self.assertFalse(self.repo.exists())

    def test_an_original_whose_vault_copy_is_damaged_is_kept_in_the_archive(self):
        damaged = self.originals[0][0]
        row = next(r for r in identity_map.bindings(self.root, backend_kind="docbank") if r["artifact_id"] == damaged)
        self.daemon_.blob(row["backend_blob_sha256"]).write_bytes(b"synthetic damaged bytes\n")
        with self.assertRaises(BackupFailure):  # the vault snapshot itself fails its read-back
            self.backend.create(self.root, self.prefix)

    def test_an_original_bound_after_the_snapshot_began_is_not_left_out(self):
        early = identity_map.held_originals(self.root, self.bank, bound_before=now())
        self.assertEqual(len(early), 3)
        self.assertEqual(identity_map.held_originals(self.root, self.bank, bound_before="2000-01-01T00:00:00+00:00"), [])

    def test_a_forged_vault_entry_fails_verification(self):
        self.backend.create(self.root, self.prefix)
        tarball = Path(str(self.prefix) + ".tar.gz")
        forged = self.base / "out" / "forged.tar.gz"
        with tarfile.open(tarball) as old, tarfile.open(forged, "w:gz") as new:
            for info in old.getmembers():
                data = old.extractfile(info).read() if info.isfile() else None
                if info.name == instance_backup.HEADER:
                    header = json.loads(data)
                    header["vault"]["files"][0]["sha256"] = "0" * 64
                    data = json.dumps(header).encode()
                    info.size = len(data)
                import io
                new.addfile(info, io.BytesIO(data) if data is not None else None)
        with self.assertRaises(instance_backup.InstanceBackupError):
            instance_backup._scan(forged, self.base / "out")

    def test_a_vault_snapshot_missing_from_the_configured_repository_fails_verification(self):
        self.backend.create(self.root, self.prefix)
        other = registry.backup("docbank", root=self.root, url=self.daemon_.url, api_key=self.daemon_.key,
                                repo=str(self.base / "another-repo"))
        other.ensure_repository()
        with self.assertRaises(BackupFailure) as raised:
            other.verify(self.prefix)
        self.assertEqual(raised.exception.code, "vault-snapshot-missing")

    def test_an_unreachable_daemon_is_a_coded_backup_failure_and_the_audit_did_not_run(self):
        self.daemon_.stop()
        with self.assertRaises(BackupFailure) as raised:
            self.backend.ensure_repository()
        self.assertEqual(raised.exception.code, "vault-backend-unavailable")

    def test_the_docbank_audit_without_a_configured_daemon_exits_not_run(self):
        from contextlib import redirect_stderr, redirect_stdout
        import io
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = integrity.main(["--root", str(self.root), "audit", "--backend", "docbank"])
        self.assertEqual((code, err.getvalue()), (2, "integrity: backend-config\n"))

    def test_the_inventory_adds_the_vault_snapshots_and_prune_leaves_them_alone(self):
        self.backend.create(self.root, self.prefix)
        inventory = self.backend.inventory(self.root)
        self.assertEqual(inventory["vault"]["snapshots"], 1)
        self.assertIn("catalog", inventory)
        self.assertNotIn("vault", self.backend.prune(self.root, apply=True))
        self.assertEqual(self.backend.inventory(self.root)["vault"]["snapshots"], 1)

    def test_a_backup_of_a_local_only_instance_names_nothing_to_leave_out(self):
        root, _ = split.build(self.base / "plain")
        manifest = self.backend.create(root, self.base / "out" / "empty")
        self.assertEqual(manifest["vault"]["files"], 0)
        self.assertIs(self.backend.verify(self.base / "out" / "empty")["ok"], True)

    def test_a_missing_local_original_is_left_to_the_bank_check_in_the_integrity_audit(self):
        for source in (self.root / "sources/intake").rglob("*.txt"):
            source.unlink()
        local = integrity.audit(self.root)
        self.assertEqual(local["mismatches"], 3)
        both = integrity.audit(self.root, stores=[self.bank])
        self.assertEqual((both["clean"], both["mismatches"]), (True, 0))

    def test_a_missing_local_original_the_bank_does_not_hold_is_still_reported(self):
        for source in (self.root / "sources/intake").rglob("*.txt"):
            source.unlink()
        row = identity_map.bindings(self.root, backend_kind="docbank")[0]
        self.daemon_.blob(row["backend_blob_sha256"]).write_bytes(b"synthetic damaged bytes\n")
        both = integrity.audit(self.root, stores=[self.bank])
        self.assertFalse(both["clean"])
        self.assertEqual(both["mismatches"], 1)


class RestoreDrillTests(DaemonCase):
    def test_back_up_both_wipe_both_restore_both_and_every_identity_map_row_verifies(self):
        report = split.drill(self.scratch(), docbank_daemon.Daemon)
        self.assertEqual((report["rows_before"], report["rows_restored"], report["rows_verified"]), (6, 6, 6))
        self.assertEqual(report["percent_rows_verified"], 100.0)
        self.assertTrue(report["same_handles"] and report["integrity_clean"] and report["verify_ok"])
        self.assertEqual(report["vault_proof"], {"content_verified": True, "sqlite_integrity": True, "manifest_stats": True})
        self.assertEqual(report["originals_left_out"], 6)


class RestoreWithoutTheVaultTests(SplitCase):
    def test_the_audit_after_restoring_only_the_stores_reports_every_bound_original(self):
        self.backend.create(self.root, self.prefix)
        kit = self.base / "restored"
        kit.mkdir()
        split.restore_stores(self.prefix, kit)
        empty = self.daemon()  # a vault that does not hold them
        bank = registry.document_store("docbank", root=kit, url=empty.url, api_key=empty.key)
        report = integrity.audit(kit, stores=[bank])
        self.assertFalse(report["clean"])
        self.assertEqual({item["problem"] for item in report["items"]}, {"missing"})
        self.assertEqual(report["mismatches"], 3)


class EvalGate(DaemonCase):
    def test_the_eval_reports_a_full_drill_and_a_smaller_librarian_archive(self):
        found = split.report()
        self.assertTrue(found["available"])
        self.assertEqual(found["drill"]["percent_rows_verified"], 100.0)
        self.assertLess(found["split"]["librarian_archive_bytes"], found["local_everything"]["archive_bytes"])


if __name__ == "__main__":
    unittest.main()
