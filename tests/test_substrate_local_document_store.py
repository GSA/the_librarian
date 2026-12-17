"""The ``local`` DocumentStore backend passes the shared contract; intake, cohort and the integrity audit
reach it through the port (Kata 54rw). Every document here is synthetic."""
from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests.substrate_contract import DocumentStoreContract
from tools.catalog import catalog_store as catalog
from tools.context_index import integrity
from tools.intake import cli as intake_cli, store as ledger, upload
from tools.substrate import registry
from tools.substrate.errors import DocumentStoreFailure, SUPERSESSION_REFUSED
from tools.substrate.local_document_store import LocalDocumentStore
from tools.substrate.ports import DocumentStore


def upload_lock_held(root):
    """True when another descriptor cannot take the upload lock right now."""
    import fcntl
    import os
    from tools.intake import store as intake_store
    path = intake_store.locations(root)[1] / "upload.lock"
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def make_instance(case):
    temp = tempfile.TemporaryDirectory()
    case.addCleanup(temp.cleanup)
    root = Path(temp.name) / "instance"
    root.mkdir()
    ledger.initialize(root)
    catalog.initialize(root)
    return root


def provenance(key, supersedes=None):
    value = {"submission_id": key, "name": f"{key}.txt", "format": "text",
             "actor": "test-runner", "reason": "Synthetic document store test"}
    if supersedes is not None:
        value["supersedes"] = supersedes
    return value


class LocalDocumentStoreContract(DocumentStoreContract, unittest.TestCase):
    def make_backend(self):
        self.root = make_instance(self)
        return registry.document_store("local", root=self.root)

    def provenance(self, key, supersedes=None):
        return provenance(key, supersedes)

    def tamper(self, version):
        sid = version.version_id.removeprefix("A-upload-").removesuffix("-original")
        (self.root / "sources/intake" / sid / f"{sid}.txt").write_bytes(b"synthetic damaged bytes\n")


class LocalSpecifics(unittest.TestCase):
    def setUp(self):
        self.root = make_instance(self)
        self.store = LocalDocumentStore(self.root)

    def put(self, key, content=b"synthetic text\n", **extra):
        return self.store.put(content, expected_sha256=hashlib.sha256(content).hexdigest(),
                              provenance={**provenance(key), **extra})

    def test_the_local_backend_satisfies_the_port_and_is_registered(self):
        self.assertIsInstance(self.store, DocumentStore)
        self.assertEqual(self.store.name, "local")
        with self.assertRaises(ValueError):
            registry.document_store("nonesuch", root=self.root)

    def test_a_put_registers_through_the_ordinary_intake_path(self):
        version = self.put("alpha")
        self.assertEqual(version.version_id, "A-upload-alpha-original")
        self.assertEqual((self.root / "sources/intake/alpha/alpha.txt").read_bytes(), b"synthetic text\n")
        self.assertEqual(ledger.inspect(self.root, "upload-alpha")["stages"][0]["status"], "succeeded")

    def test_a_submission_id_reused_for_other_bytes_keeps_the_intake_code(self):
        self.put("alpha")
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.put("alpha", b"synthetic other\n")
        self.assertEqual(raised.exception.code, "submission_conflict")

    def test_a_supersedes_that_names_no_upload_version_is_refused(self):
        for bad in ("not-an-id", "A-upload-ghost-original"):
            with self.subTest(supersedes=bad), self.assertRaises(DocumentStoreFailure):
                self.put("alpha", supersedes=bad)

    def test_a_missing_provenance_field_is_refused_with_a_code(self):
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.store.put(b"x\n", expected_sha256=hashlib.sha256(b"x\n").hexdigest(),
                           provenance={"name": "x.txt"})
        self.assertEqual(raised.exception.code, "invalid-provenance")

    def test_a_cursor_after_the_head_is_expired(self):
        cursor = self.store.changes(None).cursor
        store_id, _, _ = cursor.partition(":")
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.store.changes(f"{store_id}:99:0")
        self.assertEqual(raised.exception.code, "cursor-expired")

    def test_a_cursor_at_a_position_no_feed_emitted_is_expired(self):
        self.put("alpha")
        store_id, revision, _ = self.store.changes(None).cursor.split(":")
        for ordinal in ("7", "-1"):
            with self.subTest(ordinal=ordinal), self.assertRaises(DocumentStoreFailure) as raised:
                self.store.changes(f"{store_id}:{revision}:{ordinal}")
            self.assertEqual(raised.exception.code, "cursor-expired")

    def test_a_second_correction_of_one_version_is_refused_by_the_upload_guard_and_writes_nothing(self):
        first = self.put("alpha")
        self.put("alpha-2", b"synthetic second\n", supersedes=first.version_id)
        revision = catalog.status(self.root)["revision"]
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.put("alpha-3", b"synthetic third\n", supersedes=first.version_id)
        self.assertEqual(raised.exception.code, SUPERSESSION_REFUSED)
        self.assertEqual(catalog.status(self.root)["revision"], revision)
        self.assertFalse((self.root / "sources/intake/alpha-3").exists())
        again = self.put("alpha-2", b"synthetic second\n", supersedes=first.version_id)  # resubmission is fine
        self.assertEqual(again.version_id, "A-upload-alpha-2-original")

    def test_the_guard_runs_inside_the_upload_lock(self):
        held = []
        def guard():
            held.append(upload_lock_held(self.root))
        upload.submit(self.root, self.write("g.txt"), upload.descriptor(
            submission_id="g1", format_name="text", name="g.txt", actor="t", reason="Synthetic"), guard=guard)
        self.assertEqual(held, [True])

    def write(self, name):
        path = self.root.parent / name
        path.write_bytes(b"synthetic guard\n")
        return path

    def test_the_audit_matches_the_integrity_audit_and_reports_a_changed_file(self):
        version = self.put("alpha")
        self.assertEqual(self.store.audit_integrity(), integrity.audit(self.root))
        (self.root / "sources/intake/alpha/alpha.txt").write_bytes(b"synthetic changed\n")
        report = self.store.audit_integrity()
        self.assertFalse(report["clean"])
        self.assertEqual([item["path"] for item in report["items"]], ["sources/intake/alpha/alpha.txt"])
        self.assertIs(self.store.verify_integrity(version.version_id), False)

    def test_a_missing_retained_file_fails_integrity(self):
        version = self.put("alpha")
        (self.root / "sources/intake/alpha/alpha.txt").unlink()
        self.assertIs(self.store.verify_integrity(version.version_id), False)

    def test_mark_superseded_confirms_an_intake_correction_and_never_writes(self):
        first = self.put("alpha")
        second = self.put("alpha-2", b"synthetic second\n", supersedes=first.version_id)
        revision = catalog.status(self.root)["revision"]
        self.assertEqual(self.store.mark_superseded(first.version_id, second.version_id).superseded_by,
                         second.version_id)
        self.assertEqual(catalog.status(self.root)["revision"], revision)
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.store.mark_superseded(second.version_id, first.version_id)
        self.assertEqual(raised.exception.code, SUPERSESSION_REFUSED)


class CallersUseThePort(unittest.TestCase):
    def setUp(self):
        self.root = make_instance(self)
        self.file = self.root.parent / "notes.txt"
        self.file.write_bytes(b"synthetic notes\n")

    def run_cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = intake_cli.main(["--root", str(self.root), *args])
        return code, out.getvalue()

    SUBMIT = ("submit-file", "--submission-id", "sub-1", "--format", "text", "--actor", "test-runner",
              "--reason", "Synthetic")

    def test_submit_file_reaches_the_port_and_prints_the_same_acknowledgment(self):
        with mock.patch.object(LocalDocumentStore, "submit_file", autospec=True,
                               side_effect=LocalDocumentStore.submit_file) as spy:
            code, out = self.run_cli(*self.SUBMIT, str(self.file))
        self.assertEqual(code, 0)
        spy.assert_called_once()
        ack = json.loads(out)
        self.assertEqual(ack["receipt"]["state"], "committed")
        self.assertEqual(ack["original"]["sha256"], hashlib.sha256(b"synthetic notes\n").hexdigest())

    def test_submit_file_equals_a_direct_upload(self):
        value = upload.descriptor(submission_id="sub-1", format_name="text", name="notes.txt",
                                  actor="test-runner", reason="Synthetic")
        direct = upload.submit(self.root, self.file, value)
        _, out = self.run_cli(*self.SUBMIT, str(self.file))
        self.assertEqual(json.loads(out), {**direct, "existing": True})

    def test_the_integrity_audit_command_reaches_the_port(self):
        LocalDocumentStore(self.root).submit_file(self.file, upload.descriptor(
            submission_id="sub-1", format_name="text", name="notes.txt", actor="test-runner", reason="Synthetic"))
        out = io.StringIO()
        with mock.patch.object(LocalDocumentStore, "audit_integrity", autospec=True,
                               side_effect=LocalDocumentStore.audit_integrity) as spy, redirect_stdout(out):
            code = integrity.main(["--root", str(self.root), "audit"])
        self.assertEqual(code, 0)
        spy.assert_called_once()
        self.assertTrue(json.loads(out.getvalue())["clean"])


if __name__ == "__main__":
    unittest.main()
