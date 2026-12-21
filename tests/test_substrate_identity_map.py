"""The Librarian-owned substrate identity map (Kata 0ga7): bindings, hash checks, rebind and supersession.

Every document is synthetic. ``FakeDocBank`` (tests/fake_docbank.py) stands in for a document bank."""
from contextlib import closing
import hashlib
import io
import json
import os
import sqlite3
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from tests.fake_docbank import FakeDocBank
from tests.support import WorkspaceCase
from tools.catalog import catalog_store as catalog
from tools.catalog import storage
from tools.context_index import context_index as index
from tools.context_index import flags, integrity
from tools.extraction import extract
from tools.intake import store as ledger, upload
from tools.substrate import identity_map, registry
from tools.substrate.errors import (
    AMBIGUOUS_BINDING, BINDING_REFUSED, DocumentStoreFailure, UNKNOWN_BINDING)

ONE = b"# Plan\n\nSynthetic alpha one.\n\n## Detail\n\nSynthetic detail text.\n"
TWO = b"# Plan\n\nSynthetic alpha two.\n\n## Detail\n\nSynthetic detail text.\n"
KEY = "0f" * 12
OTHER_KEY = "1e" * 12
RECEIPT = "rcpt-" + "ab12" * 6


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


class MapCase(WorkspaceCase):
    """An instance with uploaded originals, a selected rendition, a local store and a fake docbank."""

    def setUp(self):
        super().setUp()
        ledger.initialize(self.root)
        catalog.initialize(self.root)
        self.local = registry.document_store("local", root=self.root)
        self.bank = FakeDocBank("A")
        self.outside = self.root / "outside-inbox"
        self.outside.mkdir()

    def put(self, sid, raw, **extra):
        path = self.outside / (sid + ".md")
        path.write_bytes(raw)
        value = upload.descriptor(submission_id=sid, format_name="text", name=sid + ".md",
                                  actor="test-runner", reason="Identity map test", **extra)
        return upload.submit(self.root, path, value)["records"]

    def state(self):
        return catalog.status(self.root)

    def rendition(self, receipt):
        prepared = extract.run(self.root, "prepare", receipt, "text")
        extract.run(self.root, "verify", receipt, "text")
        extract.run(self.root, "register", receipt, "text", "test-runner", self.state()["state_token"])
        child = next(r for r in catalog.read_records(self.root, receipt=receipt)["records"]
                     if r["kind"] == "artifact" and r["data"]["role"] == "generated-rendition")
        child["data"]["coverage"] = "indexed"
        catalog.submit(self.root, [child], actor="test-runner", request_id="select-" + receipt,
                       expected_state=self.state()["state_token"], reason="Select synthetic rendition")
        return prepared, child["id"]

    def select(self, *receipts):
        self.docs()
        self.config["renditions"] = []
        for receipt in receipts:
            prepared, _ = self.rendition(receipt)
            self.config["renditions"].append({
                "path": prepared["rendition"], "sha256": prepared["rendition_sha256"], "receipt_id": receipt,
                "format": "text", "context": ["documents/AGENTS.md"]})
        self.build()

    def bind(self, store, artifact, raw, **extra):
        return identity_map.bind(self.root, store, artifact, store.put_unchecked(raw), **extra)

    def rows(self):
        return identity_map.bindings(self.root)


class BindTests(MapCase):
    def test_local_and_docbank_bind_when_the_blob_hash_is_the_catalog_pin(self):
        ids = self.put("sub-1", ONE)
        local = self.local.get_version(ids["artifact_id"])
        row = identity_map.bind(self.root, self.local, ids["artifact_id"], local)
        self.assertEqual((row["backend_kind"], row["backend_version_id"], row["backend_document_id"]),
                         ("local", ids["artifact_id"], ids["artifact_id"]))
        other = self.bind(self.bank, ids["artifact_id"], ONE, upstream_key=KEY, collector_receipt_id=RECEIPT)
        self.assertEqual((other["backend_kind"], other["origin_key"], other["collector_receipt_id"]),
                         ("docbank", "collector:" + KEY, RECEIPT))
        stored = {r["backend_kind"]: r for r in self.rows()}
        for kind, found in stored.items():
            with self.subTest(kind=kind):
                self.assertEqual((found["receipt_id"], found["artifact_id"], found["source_id"],
                                  found["source_sha256"], found["backend_blob_sha256"], found["rendition_path"]),
                                 (ids["receipt_id"], ids["artifact_id"], ids["source_id"], sha(ONE), sha(ONE), None))
        self.assertEqual(stored["local"]["origin_key"], "receipt:" + ids["receipt_id"])

    def test_a_batch_binds_every_item_in_one_commit_and_a_refusal_writes_none(self):
        first, second = self.put("sub-1", ONE), self.put("sub-2", TWO)
        items = [(first["artifact_id"], self.bank.put_unchecked(ONE), None, None),
                 (second["artifact_id"], self.bank.put_unchecked(TWO), None, None)]
        rows = identity_map.bind_many(self.root, self.bank, items)
        self.assertEqual([r["artifact_id"] for r in rows], [first["artifact_id"], second["artifact_id"]])
        self.assertEqual(len(self.rows()), 2)
        third, fourth = self.put("sub-3", ONE), self.put("sub-4", TWO)
        mixed = [(third["artifact_id"], self.bank.put_unchecked(ONE), None, None),
                 (fourth["artifact_id"], self.bank.put_unchecked(ONE), None, None)]  # the second is the wrong bytes
        with self.assertRaises(integrity.IntegrityMismatch):
            identity_map.bind_many(self.root, self.bank, mixed)
        self.assertEqual(len(self.rows()), 2)

    def test_a_blob_whose_hash_is_not_the_pin_is_refused_and_nothing_is_written(self):
        ids = self.put("sub-1", ONE)
        before = (self.state(), self.rows())
        with self.assertRaises(integrity.IntegrityMismatch) as raised:
            self.bind(self.bank, ids["artifact_id"], TWO)
        self.assertEqual((raised.exception.mismatch["expected"], raised.exception.mismatch["found"]),
                         (sha(ONE), sha(TWO)))
        self.assertEqual((self.state(), self.rows()), before)

    def test_a_rendition_binds_to_its_own_hash_and_its_original_hash_is_the_source_hash(self):
        self.put("sub-1", ONE)
        self.select("D1")
        child = next(r for r in catalog.read_records(self.root, receipt="D1")["records"]
                     if r["kind"] == "artifact" and r["data"]["role"] == "generated-rendition")
        rendition_bytes = (self.root / child["data"]["path"]).read_bytes()
        row = self.bind(self.bank, child["id"], rendition_bytes)
        self.assertEqual((row["rendition_path"], row["rendition_sha256"], row["source_sha256"]),
                         (child["data"]["path"], sha(rendition_bytes), sha(ONE)))
        with self.assertRaises(integrity.IntegrityMismatch):
            self.bind(self.bank, child["id"], ONE)  # the source bytes are not the rendition

    def test_only_a_present_hashed_original_or_rendition_of_a_receipt_binds(self):
        self.put("sub-1", ONE)
        sidecar = "A-upload-sub-1-submission"
        for artifact in (sidecar, "A-missing"):
            with self.subTest(artifact=artifact), self.assertRaises(DocumentStoreFailure):
                self.bind(self.bank, artifact, ONE)
        self.assertEqual(self.rows(), [])

    def test_binding_is_idempotent_and_a_second_handle_for_one_artifact_is_refused(self):
        ids = self.put("sub-1", ONE)
        version = self.bank.put_unchecked(ONE)
        first = identity_map.bind(self.root, self.bank, ids["artifact_id"], version)
        again = identity_map.bind(self.root, self.bank, ids["artifact_id"], version)
        self.assertEqual(again, first)
        with self.assertRaises(DocumentStoreFailure) as raised:
            identity_map.bind(self.root, self.bank, ids["artifact_id"], self.bank.put_unchecked(ONE))
        self.assertEqual(raised.exception.code, BINDING_REFUSED)
        # Two artifacts cannot share one handle either.
        second = self.put("sub-2", ONE)  # the same bytes, another artifact
        revision = self.state()["revision"]
        with self.assertRaises(DocumentStoreFailure):
            identity_map.bind(self.root, self.bank, second["artifact_id"], version)
        self.assertEqual((len(self.rows()), self.state()["revision"]), (1, revision))

    def test_equal_bytes_from_different_upstream_items_have_different_join_keys(self):
        a, b = self.put("sub-1", ONE), self.put("sub-2", ONE)
        self.bind(self.bank, a["artifact_id"], ONE, upstream_key=KEY)
        self.bind(self.bank, b["artifact_id"], ONE, upstream_key=OTHER_KEY)
        keys = {(r["source_sha256"], r["origin_key"]) for r in self.rows()}
        self.assertEqual(keys, {(sha(ONE), "collector:" + KEY), (sha(ONE), "collector:" + OTHER_KEY)})

    def test_malformed_collector_identity_is_refused(self):
        ids = self.put("sub-1", ONE)
        for extra in ({"upstream_key": "nope"}, {"collector_receipt_id": "rcpt-1"}):
            with self.subTest(extra=extra), self.assertRaises(DocumentStoreFailure):
                self.bind(self.bank, ids["artifact_id"], ONE, **extra)

    def test_a_binding_never_changes_the_catalog_history_or_state_token(self):
        ids = self.put("sub-1", ONE)
        before = self.state()
        self.bind(self.bank, ids["artifact_id"], ONE)
        self.assertEqual(self.state(), before)
        self.assertEqual(catalog.read_records(self.root)["state"], before)


class StorageTests(MapCase):
    def catalog_db(self):
        return self.root / catalog.locations(self.root)[1].relative_to(self.root)

    def drop_map(self):
        """Make the catalog the shape it had before the map existed."""
        with closing(sqlite3.connect(self.catalog_db(), isolation_level=None)) as connection:
            for name, (kind, _) in reversed(list(storage.IDENTITY_OBJECTS.items())):
                connection.execute(f"DROP {kind.upper()} IF EXISTS {name}")

    def test_a_new_catalog_is_created_with_the_map(self):
        with closing(sqlite3.connect(self.catalog_db())) as connection:
            self.assertEqual(storage.identity_shape(connection), "present")

    def test_the_schema_snapshot_declares_the_map_and_its_indexes(self):
        text = (Path(__file__).resolve().parents[1] / "tools/schemas/catalog.sql").read_text()
        for name in ("substrate_identity_map", "substrate_identity_backend_version",
                     "substrate_identity_receipt_artifact", "substrate_identity_rendition",
                     "substrate_identity_join", "substrate_identity_collector"):
            self.assertIn(name, text)
        self.assertIn("(backend_kind,backend_version_id)", text)
        self.assertIn("WHERE rendition_path IS NOT NULL", text)

    def test_a_catalog_from_before_the_map_still_verifies_and_gains_the_map_on_first_bind(self):
        ids = self.put("sub-1", ONE)
        self.drop_map()
        with closing(sqlite3.connect(self.catalog_db())) as connection:
            self.assertEqual(storage.identity_shape(connection), "absent")
        self.assertEqual(identity_map.bindings(self.root), [])
        catalog.status(self.root, audit=True)
        self.bind(self.bank, ids["artifact_id"], ONE)
        with closing(sqlite3.connect(self.catalog_db())) as connection:
            self.assertEqual(storage.identity_shape(connection), "present")
        catalog.status(self.root, audit=True)

    def test_keys_are_immutable_and_bindings_cannot_be_deleted_or_made_duplicates(self):
        ids = self.put("sub-1", ONE)
        self.bind(self.bank, ids["artifact_id"], ONE)
        with closing(sqlite3.connect(self.catalog_db())) as connection:
            for statement in ("UPDATE substrate_identity_map SET artifact_id='A-other'",
                              "UPDATE substrate_identity_map SET source_sha256='" + "0" * 64 + "'",
                              "UPDATE substrate_identity_map SET backend_blob_sha256='" + "0" * 64 + "'",
                              "DELETE FROM substrate_identity_map"):
                with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(statement)
            # Handles may change (that is rebind); nothing else may.
            connection.execute("UPDATE substrate_identity_map SET backend_version_id='NEW'")

    def test_the_declared_unique_indexes_hold(self):
        ids = self.put("sub-1", ONE)
        row = self.bind(self.bank, ids["artifact_id"], ONE)
        columns = list(row)
        with closing(sqlite3.connect(self.catalog_db())) as connection:
            insert = f"INSERT INTO substrate_identity_map({','.join(columns)}) VALUES ({','.join('?' * len(columns))})"
            clash = dict(row, artifact_id="A-other")  # same (backend_kind, backend_version_id)
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(insert, tuple(clash.values()))
            clash = dict(row, backend_version_id="OTHER")  # same (receipt_id, backend_kind, artifact_id)
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(insert, tuple(clash.values()))
            clash = dict(row, backend_blob_sha256="0" * 64)  # blob hash must be the pinned source/rendition hash
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(insert, tuple(dict(clash, backend_version_id="X", artifact_id="A-x").values()))

    def test_a_partial_or_altered_map_is_refused_not_repaired(self):
        ids = self.put("sub-1", ONE)
        self.bind(self.bank, ids["artifact_id"], ONE)
        with closing(sqlite3.connect(self.catalog_db(), isolation_level=None)) as connection:
            connection.execute("DROP INDEX substrate_identity_join")
        with self.assertRaisesRegex(catalog.CatalogError, "identity map"):
            catalog.status(self.root, audit=True)

    def test_a_repinned_artifact_makes_its_stale_binding_fail_closed_and_show_in_the_audit(self):
        ids = self.put("sub-1", ONE)
        handle = self.bind(self.bank, ids["artifact_id"], ONE)["backend_version_id"]
        record = next(r for r in catalog.read_records(self.root, receipt="D1")["records"]
                      if r["id"] == ids["artifact_id"])
        record["data"]["sha256"] = sha(TWO)
        catalog.submit(self.root, [record], actor="test-runner", request_id="repin",
                       expected_state=self.state()["state_token"], reason="Synthetic re-pin")
        with self.assertRaises(integrity.IntegrityMismatch):
            identity_map.read_verified(self.root, self.bank, handle)
        [item] = [i for i in integrity.audit(self.root, stores=[self.bank])["items"] if i.get("backend")]
        self.assertEqual((item["problem"], item["expected"], item["found"]), ("hash-differs", sha(TWO), sha(ONE)))

    def repin(self, ids):
        record = next(r for r in catalog.read_records(self.root, receipt="D1")["records"]
                      if r["id"] == ids["artifact_id"])
        record["data"]["sha256"] = sha(TWO)
        catalog.submit(self.root, [record], actor="test-runner", request_id="repin",
                       expected_state=self.state()["state_token"], reason="Synthetic re-pin")

    def test_a_stale_binding_is_recovered_by_repin_and_the_audit_is_clean(self):
        ids = self.put("sub-1", ONE)
        before = self.bind(self.bank, ids["artifact_id"], ONE)
        self.repin(ids)
        new = self.bank.put_unchecked(TWO)
        candidate = {"artifact_id": ids["artifact_id"], "backend_document_id": new.document_id,
                     "backend_version_id": new.version_id, "backend_blob_sha256": new.sha256}
        [row] = identity_map.repin(self.root, self.bank, [candidate])
        self.assertEqual((row["source_sha256"], row["backend_blob_sha256"], row["backend_version_id"]),
                         (sha(TWO), sha(TWO), new.version_id))
        for key in ("receipt_id", "artifact_id", "source_id", "origin_key", "collector_receipt_id"):
            self.assertEqual(row[key], before[key])
        self.assertEqual(identity_map.read_verified(self.root, self.bank, new.version_id), TWO)
        self.assertEqual([i for i in integrity.audit(self.root, stores=[self.bank])["items"] if i.get("backend")], [])
        catalog.status(self.root, audit=True)

    def test_repin_refuses_a_wrong_blob_a_fresh_binding_and_a_hand_edited_hash(self):
        ids = self.put("sub-1", ONE)
        self.bind(self.bank, ids["artifact_id"], ONE)
        stale = self.bank.put_unchecked(ONE)
        candidate = {"artifact_id": ids["artifact_id"], "backend_document_id": stale.document_id,
                     "backend_version_id": stale.version_id, "backend_blob_sha256": stale.sha256}
        with self.assertRaises(DocumentStoreFailure) as raised:  # not stale yet
            identity_map.repin(self.root, self.bank, [candidate])
        self.assertEqual(raised.exception.code, BINDING_REFUSED)
        self.repin(ids)
        with self.assertRaises(integrity.IntegrityMismatch):  # replacement is not the current pin
            identity_map.repin(self.root, self.bank, [candidate])
        with closing(sqlite3.connect(self.catalog_db())) as connection:  # SQL cannot move hashes off the pin
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE substrate_identity_map SET source_sha256=?,backend_blob_sha256=?",
                                   ("0" * 64, "0" * 64))

    def test_the_map_travels_in_a_catalog_backup_and_restore(self):
        ids = self.put("sub-1", ONE)
        self.bind(self.bank, ids["artifact_id"], ONE)
        before = self.rows()
        snapshot = Path(catalog.backup(self.root)["snapshot"])
        catalog.verify_backup(snapshot)
        with closing(sqlite3.connect(self.catalog_db(), isolation_level=None)) as connection:
            connection.execute("DROP TRIGGER substrate_identity_kept")
            connection.execute("DELETE FROM substrate_identity_map")
            connection.execute(storage.IDENTITY_OBJECTS["substrate_identity_kept"][1])
        os.utime(self.catalog_db())
        catalog.restore(self.root, snapshot, expected_state=catalog.status(self.root)["state_token"])
        self.assertEqual(self.rows(), before)

    def test_selection_scope_returns_only_the_rows_of_the_named_receipts(self):
        a, b = self.put("sub-1", ONE), self.put("sub-2", TWO)
        self.bind(self.bank, a["artifact_id"], ONE)
        self.bind(self.bank, b["artifact_id"], TWO)
        self.assertEqual({r["receipt_id"] for r in identity_map.bindings(self.root, receipt_ids=[a["receipt_id"]])},
                         {a["receipt_id"]})
        self.assertEqual(identity_map.bindings(self.root, receipt_ids=[]), [])
        self.assertEqual(len(identity_map.bindings(self.root)), 2)


class ReadTests(MapCase):
    def test_a_bound_read_is_verified_and_a_changed_blob_fails_closed(self):
        ids = self.put("sub-1", ONE)
        row = self.bind(self.bank, ids["artifact_id"], ONE)
        handle = row["backend_version_id"]
        self.assertEqual(identity_map.read_verified(self.root, self.bank, handle), ONE)
        self.assertEqual(identity_map.get(self.root, self.bank, handle).sha256, sha(ONE))
        self.bank.tamper(handle, TWO)  # the bank now reports the changed blob's own hash
        with self.assertRaises(integrity.IntegrityMismatch) as raised:
            identity_map.read_verified(self.root, self.bank, handle)
        self.assertEqual(raised.exception.mismatch["expected"], sha(ONE))
        with self.assertRaises(integrity.IntegrityMismatch):
            identity_map.get(self.root, self.bank, handle)

    def test_a_blob_changed_behind_the_banks_back_fails_closed(self):
        ids = self.put("sub-1", ONE)
        handle = self.bind(self.bank, ids["artifact_id"], ONE)["backend_version_id"]
        self.bank.blobs[handle] = TWO  # the bank still reports the old hash
        with self.assertRaises(integrity.IntegrityMismatch) as raised:
            identity_map.read_verified(self.root, self.bank, handle)
        self.assertEqual(raised.exception.mismatch["problem"], "hash-differs")

    def test_an_unbound_handle_is_refused_with_a_code(self):
        self.put("sub-1", ONE)
        with self.assertRaises(DocumentStoreFailure) as raised:
            identity_map.read_verified(self.root, self.bank, "NOPE")
        self.assertEqual(raised.exception.code, UNKNOWN_BINDING)


class AuditTests(MapCase):
    def test_the_audit_reports_a_changed_backend_blob_and_record_flags_the_document(self):
        self.put("sub-1", ONE)
        self.select("D1")
        original = "A-upload-sub-1-original"
        handle = self.bind(self.bank, original, ONE)["backend_version_id"]
        clean = integrity.audit(self.root, stores=[self.bank])
        self.assertEqual((clean["clean"], clean["checked"] > integrity.audit(self.root)["checked"]), (True, True))
        self.bank.tamper(handle, TWO)
        report = integrity.audit(self.root, stores=[self.bank])
        [item] = report["items"]
        self.assertEqual((item["problem"], item["kind"], item["backend"], item["record"], item["receipt"]),
                         ("hash-differs", "original", "docbank", original, "D1"))
        self.assertTrue(integrity.audit(self.root)["clean"])  # the local files are untouched
        recorded = flags.record(self.db, {**report, "items": report["items"]}, "2026-01-01T00:00:00+00:00",
                                flags.identity(self.db))
        self.assertTrue(recorded)
        with closing(index.readonly(self.db)) as db:
            found = index.search(db, "alpha", 10, None, root=self.root)
        self.assertIn("integrity-changed", json.dumps(found))

    def test_a_missing_backend_blob_is_reported_as_missing(self):
        ids = self.put("sub-1", ONE)
        handle = self.bind(self.bank, ids["artifact_id"], ONE)["backend_version_id"]
        del self.bank.versions_by_id[handle]
        [item] = integrity.audit(self.root, stores=[self.bank])["items"]
        self.assertEqual(item["problem"], "missing")


class FailClosedTests(MapCase):
    def edit(self, artifact_id, receipt="D1", **changes):
        record = next(r for r in catalog.read_records(self.root, receipt=receipt)["records"]
                      if r["id"] == artifact_id)
        record["data"].update(changes)
        catalog.submit(self.root, [record], actor="test-runner", request_id="edit-" + "-".join(changes),
                       expected_state=self.state()["state_token"], reason="Synthetic catalog change")

    def test_a_deleted_or_unresolved_artifact_is_neither_served_nor_audited_clean(self):
        for presence in ("reported-deleted", "unresolved"):
            with self.subTest(presence=presence):
                self.setUp()
                ids = self.put("sub-1", ONE)
                handle = self.bind(self.bank, ids["artifact_id"], ONE)["backend_version_id"]
                self.edit(ids["artifact_id"], presence=presence)
                for call in (identity_map.get, identity_map.read_verified):
                    with self.assertRaises(integrity.IntegrityMismatch) as raised:
                        call(self.root, self.bank, handle)
                    self.assertEqual(raised.exception.mismatch["problem"], "missing")
                [item] = [i for i in integrity.audit(self.root, stores=[self.bank])["items"] if i.get("backend")]
                self.assertEqual((item["problem"], item["record"]), ("missing", ids["artifact_id"]))

    def test_a_rendition_of_a_deleted_or_unresolved_original_is_refused_without_changing_the_map(self):
        for presence in ("reported-deleted", "unresolved"):
            with self.subTest(presence=presence):
                self.setUp()
                self.put("sub-1", ONE)
                self.select("D1")
                child = next(r for r in catalog.read_records(self.root, receipt="D1")["records"]
                             if r["kind"] == "artifact" and r["data"]["role"] == "generated-rendition")
                raw = (self.root / child["data"]["path"]).read_bytes()
                self.edit("A-upload-sub-1-original", presence=presence)
                before = self.rows()
                with self.assertRaises(DocumentStoreFailure) as raised:
                    self.bind(self.bank, child["id"], raw)
                self.assertEqual(raised.exception.code, BINDING_REFUSED)
                self.assertEqual(self.rows(), before)

    def test_an_unhashed_pathless_original_fails_closed_with_a_named_audit_entry_that_flags_its_document(self):
        self.put("sub-1", ONE)
        self.select("D1")
        original = "A-upload-sub-1-original"
        handle = self.bind(self.bank, original, ONE)["backend_version_id"]
        self.edit(original, presence="unresolved", path=None, sha256=None, hash_basis="unknown")
        with self.assertRaises(integrity.IntegrityMismatch):  # not a TypeError
            identity_map.read_verified(self.root, self.bank, handle)
        report = integrity.audit(self.root, stores=[self.bank])
        [item] = [i for i in report["items"] if i.get("backend")]
        self.assertEqual((item["path"], item["kind"], item["receipt"]), (original, "original", "D1"))
        self.assertTrue(flags.record(self.db, report, "2026-01-01T00:00:00+00:00", flags.identity(self.db)))
        with closing(index.readonly(self.db)) as db:
            self.assertIn("integrity-changed", json.dumps(index.search(db, "alpha", 10, None, root=self.root)))

    def test_a_backend_outage_in_the_audit_is_raised_not_reported_as_a_missing_blob(self):
        ids = self.put("sub-1", ONE)
        handle = self.bind(self.bank, ids["artifact_id"], ONE)["backend_version_id"]

        def outage(version_id):
            raise DocumentStoreFailure("backend-unavailable")
        self.bank.read = outage
        with self.assertRaises(DocumentStoreFailure) as raised:
            identity_map.audit(self.root, self.bank)
        self.assertEqual(raised.exception.code, "backend-unavailable")
        del self.bank.read
        self.assertEqual(identity_map.audit(self.root, self.bank)[1], 0)
        self.assertEqual(identity_map.read_verified(self.root, self.bank, handle), ONE)

    def test_a_rendition_whose_original_was_repinned_is_stale(self):
        self.put("sub-1", ONE)
        self.select("D1")
        child = next(r for r in catalog.read_records(self.root, receipt="D1")["records"]
                     if r["kind"] == "artifact" and r["data"]["role"] == "generated-rendition")
        rendition_bytes = (self.root / child["data"]["path"]).read_bytes()
        handle = self.bind(self.bank, child["id"], rendition_bytes)["backend_version_id"]
        self.assertEqual(identity_map.read_verified(self.root, self.bank, handle), rendition_bytes)
        self.edit("A-upload-sub-1-original", sha256=sha(TWO))
        with self.assertRaises(integrity.IntegrityMismatch) as raised:
            identity_map.read_verified(self.root, self.bank, handle)
        self.assertEqual(raised.exception.mismatch["problem"], "binding-stale")
        [item] = [i for i in integrity.audit(self.root, stores=[self.bank])["items"] if i.get("backend")]
        self.assertEqual((item["problem"], item["kind"]), ("binding-stale", "extraction"))

    def test_repin_refuses_two_candidates_for_one_artifact_and_writes_nothing(self):
        ids = self.put("sub-1", ONE)
        before = self.bind(self.bank, ids["artifact_id"], ONE)
        self.edit(ids["artifact_id"], sha256=sha(TWO))
        candidates = []
        for _ in range(2):
            new = self.bank.put_unchecked(TWO)
            candidates.append({"artifact_id": ids["artifact_id"], "backend_document_id": new.document_id,
                               "backend_version_id": new.version_id, "backend_blob_sha256": new.sha256})
        with self.assertRaises(DocumentStoreFailure) as raised:
            identity_map.repin(self.root, self.bank, candidates)
        self.assertEqual(raised.exception.code, AMBIGUOUS_BINDING)
        self.assertEqual(self.rows(), [before])

    def test_repin_follows_a_changed_rendition_path(self):
        self.put("sub-1", ONE)
        self.select("D1")
        child = next(r for r in catalog.read_records(self.root, receipt="D1")["records"]
                     if r["kind"] == "artifact" and r["data"]["role"] == "generated-rendition")
        raw = (self.root / child["data"]["path"]).read_bytes()
        self.bind(self.bank, child["id"], raw)
        moved = child["data"]["path"] + ".moved"
        (self.root / moved).write_bytes(raw + b"\nmore\n")
        self.edit(child["id"], path=moved, sha256=sha(raw + b"\nmore\n"), bytes=len(raw) + 6)
        new = self.bank.put_unchecked(raw + b"\nmore\n")
        [row] = identity_map.repin(self.root, self.bank, [{
            "artifact_id": child["id"], "backend_document_id": new.document_id,
            "backend_version_id": new.version_id, "backend_blob_sha256": new.sha256}])
        self.assertEqual((row["rendition_path"], row["rendition_sha256"]), (moved, sha(raw + b"\nmore\n")))


class RebindTests(MapCase):
    def candidates(self, bank, blobs):
        found = []
        for row, raw in blobs:
            version = bank.put_unchecked(raw)
            found.append({"backend_document_id": version.document_id, "backend_version_id": version.version_id,
                          "backend_blob_sha256": version.sha256, "source_sha256": row["source_sha256"],
                          "origin_key": row["origin_key"], "rendition_sha256": row["rendition_sha256"]})
        return found

    def test_a_reseeded_backend_rebinds_without_changing_any_librarian_identity_or_locator(self):
        ids = self.put("sub-1", ONE)
        self.select("D1")
        child = next(r for r in catalog.read_records(self.root, receipt="D1")["records"]
                     if r["kind"] == "artifact" and r["data"]["role"] == "generated-rendition")
        rendition_bytes = (self.root / child["data"]["path"]).read_bytes()
        self.bind(self.bank, ids["artifact_id"], ONE, upstream_key=KEY)
        self.bind(self.bank, child["id"], rendition_bytes, upstream_key=KEY)
        stable = lambda: {
            "state": self.state(), "selection": self.manifest.read_bytes(), "index": self.db.read_bytes(),
            "ids": [(r["receipt_id"], r["artifact_id"], r["source_id"], r["rendition_path"], r["source_sha256"],
                     r["rendition_sha256"], r["origin_key"]) for r in self.rows()]}
        before, old_handles = stable(), {r["artifact_id"]: r["backend_version_id"] for r in self.rows()}
        reseeded = FakeDocBank("B")
        rows = {r["artifact_id"]: r for r in self.rows()}
        report = identity_map.rebind(self.root, reseeded, self.candidates(
            reseeded, [(rows[ids["artifact_id"]], ONE), (rows[child["id"]], rendition_bytes)]))
        self.assertEqual((report["rebound"], report["unchanged"], report["unmatched"], report["unbound"]),
                         (2, 0, [], []))
        after = stable()
        self.assertEqual(after, before)
        new_handles = {r["artifact_id"]: r["backend_version_id"] for r in self.rows()}
        self.assertNotEqual(new_handles, old_handles)
        self.assertEqual(identity_map.read_verified(self.root, reseeded, new_handles[ids["artifact_id"]]), ONE)
        # A second rebind with the same handles changes nothing.
        again = identity_map.rebind(self.root, reseeded, [
            {"backend_document_id": r["backend_document_id"], "backend_version_id": r["backend_version_id"],
             "backend_blob_sha256": r["backend_blob_sha256"], "source_sha256": r["source_sha256"],
             "origin_key": r["origin_key"], "rendition_sha256": r["rendition_sha256"]} for r in self.rows()])
        self.assertEqual((again["rebound"], again["unchanged"]), (0, 2))

    def test_version_pins_give_the_same_answer_before_and_after_a_rebind(self):
        self.put("sub-1", ONE)
        self.select("D1")
        locator = self.config["renditions"][0]["path"] + "#line-1"
        from tests.test_evidence import MARKER
        import sys
        from unittest.mock import patch
        from tools.context_index import cli

        def run(*argv, stdin=""):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err), patch.object(sys, "stdin", io.StringIO(stdin)):
                code = cli.main(["--root", str(self.root), *argv])
            return code, out.getvalue()
        block = run("evidence-render", locator)[1]
        states = lambda: [i["state"] for i in json.loads(run("evidence-check", stdin=block)[1])["items"]]
        original = "A-upload-sub-1-original"
        self.bind(self.bank, original, ONE)
        self.assertEqual(states(), ["current"])
        row = self.rows()[0]
        reseeded = FakeDocBank("B")
        identity_map.rebind(self.root, reseeded, self.candidates(reseeded, [(row, ONE)]))
        self.assertEqual(states(), ["current"])
        self.assertEqual(json.loads(MARKER.findall(block)[0])["locator"], locator)

    def test_a_candidate_with_the_wrong_hash_is_refused_and_nothing_changes(self):
        ids = self.put("sub-1", ONE)
        self.bind(self.bank, ids["artifact_id"], ONE, upstream_key=KEY)
        row = self.rows()[0]
        reseeded = FakeDocBank("B")
        bad = self.candidates(reseeded, [(row, TWO)])
        bad[0]["source_sha256"] = row["source_sha256"]
        with self.assertRaises(integrity.IntegrityMismatch):
            identity_map.rebind(self.root, reseeded, bad)
        self.assertEqual(self.rows(), [row])

    def test_unmatched_candidates_and_unbound_artifacts_are_reported_and_a_clash_writes_nothing(self):
        a, b = self.put("sub-1", ONE), self.put("sub-2", TWO)
        self.bind(self.bank, a["artifact_id"], ONE, upstream_key=KEY)
        self.bind(self.bank, b["artifact_id"], TWO, upstream_key=OTHER_KEY)
        rows = {r["artifact_id"]: r for r in self.rows()}
        reseeded = FakeDocBank("B")
        report = identity_map.rebind(self.root, reseeded, self.candidates(reseeded, [(rows[a["artifact_id"]], ONE)])
                                     + [{"backend_document_id": "X", "backend_version_id": "Y",
                                         "backend_blob_sha256": sha(b"other"), "source_sha256": sha(b"other"),
                                         "origin_key": "receipt:D99", "rendition_sha256": None}])
        self.assertEqual((report["rebound"], len(report["unmatched"]), report["unbound"]),
                         (1, 1, [b["artifact_id"]]))
        before = self.rows()
        twice = self.candidates(reseeded, [(rows[a["artifact_id"]], ONE)]) * 2
        with self.assertRaises(DocumentStoreFailure) as raised:
            identity_map.rebind(self.root, reseeded, twice)
        self.assertEqual(raised.exception.code, AMBIGUOUS_BINDING)
        self.assertEqual(self.rows(), before)

    def test_a_rebind_only_touches_the_named_backend_kind(self):
        ids = self.put("sub-1", ONE)
        local = self.local.get_version(ids["artifact_id"])
        identity_map.bind(self.root, self.local, ids["artifact_id"], local)
        self.bind(self.bank, ids["artifact_id"], ONE, upstream_key=KEY)
        report = identity_map.rebind(self.root, FakeDocBank("B"), [])
        self.assertEqual(report["unbound"], [ids["artifact_id"]])
        self.assertEqual(len(self.rows()), 2)


class SupersessionTests(MapCase):
    def setUp(self):
        super().setUp()
        self.first = self.put("sub-1", ONE)
        self.second = self.put("sub-2", TWO, correction_of="sub-1")
        self.select("D2")

    def superseded(self):
        config, _ = index.load_manifest(self.manifest, self.root)
        return index.renditions.superseded(self.root, config, index.rendition_api(self.root))

    def test_the_catalog_supersession_is_unchanged_by_binding_a_backend(self):
        before = self.superseded()
        self.assertEqual([(r["receipt_id"], r["superseded_by_receipt"]) for r in before], [("D1", "D2")])
        for key, ids, raw in (("a", self.first, ONE), ("b", self.second, TWO)):
            self.bind(self.bank, ids["artifact_id"], raw, upstream_key=KEY if key == "a" else OTHER_KEY)
        self.assertEqual(self.superseded(), before)
        self.build()
        with closing(index.readonly(self.db)) as db:
            rows = [tuple(r) for r in db.execute("SELECT receipt_id,superseded_by_receipt FROM superseded_receipts")]
        self.assertEqual(rows, [("D1", "D2")])

    def test_binding_the_pair_marks_the_old_handle_superseded_by_the_new_one(self):
        old = self.bind(self.bank, self.first["artifact_id"], ONE)["backend_version_id"]
        self.assertIsNone(self.bank.get_version(old).superseded_by)
        new = self.bind(self.bank, self.second["artifact_id"], TWO)["backend_version_id"]
        self.assertEqual(self.bank.get_version(old).superseded_by, new)
        self.assertEqual(self.bank.calls, [(old, new)])
        # The local backend answers the same: its chain is the catalog's version-of relationship.
        self.assertEqual(self.local.get_version(self.first["artifact_id"]).superseded_by, self.second["artifact_id"])
        self.assertEqual(identity_map.propagate_supersession(self.root, self.bank), [(old, new)])  # idempotent

    def test_either_binding_order_gives_the_same_result(self):
        new = self.bind(self.bank, self.second["artifact_id"], TWO)["backend_version_id"]
        self.assertEqual(self.bank.calls, [])
        old = self.bind(self.bank, self.first["artifact_id"], ONE)["backend_version_id"]
        self.assertEqual(self.bank.get_version(old).superseded_by, new)

    def test_a_rebind_repoints_supersession_at_the_new_handles(self):
        self.bind(self.bank, self.first["artifact_id"], ONE, upstream_key=KEY)
        self.bind(self.bank, self.second["artifact_id"], TWO, upstream_key=OTHER_KEY)
        reseeded = FakeDocBank("B")
        rows = {r["artifact_id"]: r for r in self.rows()}
        found = []
        for ids, raw in ((self.first, ONE), (self.second, TWO)):
            version = reseeded.put_unchecked(raw)
            row = rows[ids["artifact_id"]]
            found.append({"backend_document_id": version.document_id, "backend_version_id": version.version_id,
                          "backend_blob_sha256": version.sha256, "source_sha256": row["source_sha256"],
                          "origin_key": row["origin_key"], "rendition_sha256": None})
        identity_map.rebind(self.root, reseeded, found)
        new = {r["artifact_id"]: r["backend_version_id"] for r in self.rows()}
        self.assertEqual(reseeded.get_version(new[self.first["artifact_id"]]).superseded_by,
                         new[self.second["artifact_id"]])

    def test_a_partial_reseed_reports_the_unbound_predecessor_and_defers_its_supersession(self):
        old = self.bind(self.bank, self.first["artifact_id"], ONE, upstream_key=KEY)
        new = self.bind(self.bank, self.second["artifact_id"], TWO, upstream_key=OTHER_KEY)
        reseeded = FakeDocBank("B")
        version = reseeded.put_unchecked(TWO)
        report = identity_map.rebind(self.root, reseeded, [{
            "backend_document_id": version.document_id, "backend_version_id": version.version_id,
            "backend_blob_sha256": version.sha256, "source_sha256": new["source_sha256"],
            "origin_key": new["origin_key"], "rendition_sha256": None}])
        self.assertEqual((report["rebound"], report["unbound"]), (1, [self.first["artifact_id"]]))
        self.assertEqual(report["deferred_supersession"], [(old["backend_version_id"], version.version_id)])
        # Completing the re-seed propagates the deferred pair.
        again = reseeded.put_unchecked(ONE)
        report = identity_map.rebind(self.root, reseeded, [{
            "backend_document_id": again.document_id, "backend_version_id": again.version_id,
            "backend_blob_sha256": again.sha256, "source_sha256": old["source_sha256"],
            "origin_key": old["origin_key"], "rendition_sha256": None}])
        self.assertEqual(report["deferred_supersession"], [])
        self.assertEqual(reseeded.get_version(again.version_id).superseded_by, version.version_id)

    def test_both_originals_stay_bound_after_the_supersession_is_propagated(self):
        self.bind(self.bank, self.first["artifact_id"], ONE)
        self.bind(self.bank, self.second["artifact_id"], TWO)
        row = identity_map.bindings(self.root, backend_kind="docbank")
        self.assertEqual(len(row), 2)


if __name__ == "__main__":
    import unittest
    unittest.main()
