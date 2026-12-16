"""Manual file upload and local-drop intake over the durable ledger."""
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from tools.catalog import catalog_store as catalog
from tools.intake import cli, runner, store, upload
from tools.intake.contracts import IntakeError

TEXT = b"Operator supplied notes.\n"


def value(sid="sub-1", name="notes.txt", fmt="text", **extra):
    return upload.descriptor(submission_id=sid, format_name=fmt, name=name,
                             actor="test-runner", reason="Structural upload test", **extra)


class UploadCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "instance"
        self.root.mkdir()
        self.outside = Path(self.temp.name) / "outside"
        self.outside.mkdir()
        store.initialize(self.root)
        catalog.initialize(self.root)

    def file(self, name="notes.txt", raw=TEXT):
        path = self.outside / name
        path.write_bytes(raw)
        return path

    def records(self):
        return {r["id"]: r for r in catalog.read_records(self.root, limit=100)["records"]}

    def assertCode(self, code, call, *args, **kwargs):
        with self.assertRaises(IntakeError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)


RECEIPT = "rcpt-" + "ab12" * 6
UPSTREAM_KEY = "0f" * 12


def collector_value(sid="col-1", **extra):
    """A drop descriptor as the Collector (the_collector#71j2) writes it: optional receipt identity at the root
    and ``upstream_id`` / ``instance`` in the origin. Synthetic values only."""
    base = {"collector_receipt_id": RECEIPT, "upstream_key": UPSTREAM_KEY, **extra}
    described = dict(value(sid, origin_system="example-wiki", origin_locator="pages/1", origin_version="3"), **base)
    described["origin"] = {**described["origin"], "upstream_id": "1", "instance": "wiki.example.test"}
    return described


class CollectorIdentityTests(UploadCase):
    def test_a_collector_descriptor_is_accepted_and_keeps_its_receipt_identity(self):
        checked = upload.validate_descriptor(collector_value())
        self.assertEqual((checked["collector_receipt_id"], checked["upstream_key"]), (RECEIPT, UPSTREAM_KEY))
        self.assertEqual((checked["origin"]["upstream_id"], checked["origin"]["instance"]), ("1", "wiki.example.test"))
        ack = upload.submit(self.root, self.file(), collector_value())
        self.assertEqual(ack["receipt"]["state"], "committed")
        self.assertEqual(upload.receipt_identity(checked),
                         {"collector_receipt_id": RECEIPT, "upstream_key": UPSTREAM_KEY,
                          "upstream_id": "1", "instance": "wiki.example.test"})

    def test_a_legacy_descriptor_has_no_collector_identity(self):
        self.assertEqual(upload.receipt_identity(upload.validate_descriptor(value())),
                         {"collector_receipt_id": None, "upstream_key": None, "upstream_id": None, "instance": None})

    def test_the_sidecar_is_the_same_with_or_without_the_collector_fields(self):
        plain = value("col-1", origin_system="example-wiki", origin_locator="pages/1", origin_version="3")
        first = upload.submit(self.root, self.file(), plain)
        sidecar = (self.root / first["original"]["path"]).with_name(upload.SIDECAR)
        before = sidecar.read_bytes()
        self.assertNotIn(b"rcpt-", before)
        self.assertNotIn(b"upstream", before)
        self.assertEqual(first["origin"], {"kind": "declared-remote", "system": "example-wiki",
                                           "locator": "pages/1", "version": "3"})
        catalog_revision = catalog.status(self.root)["revision"]
        again = upload.submit(self.root, self.file(), collector_value())
        self.assertTrue(again["existing"])
        self.assertEqual({**again, "existing": False}, first)
        self.assertEqual(sidecar.read_bytes(), before)
        self.assertEqual(catalog.status(self.root)["revision"], catalog_revision)

    def test_restaging_an_ingested_submission_with_the_new_fields_in_a_chunk_does_not_conflict(self):
        plain = value("col-1", origin_system="example-wiki", origin_locator="pages/1", origin_version="3")
        upload.submit(self.root, self.file(), plain)
        [outcome] = upload.stage_submissions(self.root, [(self.file(), collector_value())])
        self.assertEqual(outcome, ("upload-col-1", True))

    def test_other_changes_still_conflict_when_the_new_fields_are_present(self):
        upload.submit(self.root, self.file(), collector_value())
        self.assertCode("submission_conflict", upload.submit, self.root, self.file(raw=b"Changed.\n"), collector_value())
        changed = collector_value()
        changed["origin"]["version"] = "4"
        self.assertCode("submission_conflict", upload.submit, self.root, self.file(), changed)

    def test_a_drop_with_collector_fields_submits_and_resubmits(self):
        drop = self.outside / "drop"
        drop.mkdir()
        (drop / upload.DROP_MARKER).write_text("")
        (drop / "a.txt").write_bytes(TEXT)
        (drop / ("a.txt" + upload.DESCRIPTOR_SUFFIX)).write_text(json.dumps(collector_value(name="a.txt")))
        self.assertEqual(upload.drop_scan(drop)["entries"][0]["state"], "ready")
        self.assertEqual(upload.drop_submit(self.root, drop)["submitted"], 1)
        self.assertTrue(upload.drop_submit(self.root, drop)["entries"][0]["acknowledgment"]["existing"])

    def test_null_fields_are_accepted_for_an_operator_supplied_origin_and_values_are_refused(self):
        plain = value()
        nulls = {**plain, "collector_receipt_id": None, "upstream_key": None,
                 "origin": {**plain["origin"], "upstream_id": None, "instance": None}}
        self.assertEqual(upload.receipt_identity(upload.validate_descriptor(nulls)),
                         upload.receipt_identity(upload.validate_descriptor(plain)))
        for field, bad in (("collector_receipt_id", RECEIPT), ("upstream_key", UPSTREAM_KEY)):
            with self.subTest(field=field):
                self.assertCode("invalid_origin", upload.validate_descriptor, {**nulls, field: bad})
        self.assertCode("invalid_origin", upload.validate_descriptor,
                        {**nulls, "origin": {**nulls["origin"], "upstream_id": "1"}})

    def test_malformed_collector_fields_are_refused_and_unknown_keys_still_are(self):
        good = collector_value()
        bad = {"collector_receipt_id": ["rcpt-1", "RCPT-" + "ab12" * 6, "rcpt-" + "AB12" * 6, 7, ""],
               "upstream_key": ["0f" * 11, "0F" * 12, "z" * 24, 7, ""]}
        for field, values in bad.items():
            for item in values:
                with self.subTest(field=field, value=item):
                    self.assertCode("invalid_descriptor", upload.validate_descriptor, {**good, field: item})
        for field in ("upstream_id", "instance"):
            for item in ("", 7, "x" * 2001, "a\nb"):
                with self.subTest(field=field, value=item):
                    self.assertCode("invalid_origin", upload.validate_descriptor,
                                    {**good, "origin": {**good["origin"], field: item}})
        self.assertCode("invalid_request", upload.validate_descriptor, {**good, "surprise": 1})
        self.assertCode("invalid_request", upload.validate_descriptor,
                        {**good, "origin": {**good["origin"], "surprise": 1}})

    def test_the_collector_fields_are_each_optional_and_apply_to_local_path_origins(self):
        only_key = {k: v for k, v in collector_value().items() if k != "collector_receipt_id"}
        self.assertIsNone(upload.receipt_identity(upload.validate_descriptor(only_key))["collector_receipt_id"])
        local = value("col-2", name="b.txt", origin_kind="local-path", origin_system="example-inbox",
                      origin_locator="a/b.txt")
        local = {**local, "collector_receipt_id": RECEIPT, "upstream_key": UPSTREAM_KEY,
                 "origin": {**local["origin"], "upstream_id": "a/b.txt", "instance": None}}
        self.assertEqual(upload.receipt_identity(upload.validate_descriptor(local))["upstream_id"], "a/b.txt")
        self.assertEqual(upload.submit(self.root, self.file("b.txt"), local)["receipt"]["state"], "committed")


class SubmitTests(UploadCase):
    def test_submission_stages_registers_and_reports_receipt_separately(self):
        ack = upload.submit(self.root, self.file(), value())
        self.assertEqual(ack["receipt"]["state"], "committed")
        self.assertEqual(ack["processing"], {"extraction": "not-started", "review": "not-started",
                                             "selection": "not-selected", "qualified": False})
        self.assertFalse(ack["existing"])
        self.assertEqual(ack["original"]["sha256"], hashlib.sha256(TEXT).hexdigest())
        retained = self.root / ack["original"]["path"]
        self.assertEqual(retained.read_bytes(), TEXT)
        self.assertEqual(stat.S_IMODE(retained.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(retained.parent.stat().st_mode), 0o700)
        self.assertTrue(ack["original"]["path"].startswith("sources/intake/sub-1/"))
        records = self.records()
        artifact = records[ack["records"]["artifact_id"]]["data"]
        self.assertEqual((artifact["role"], artifact["coverage"], artifact["extraction"]),
                         ("original", "pending-extraction", "pending"))
        receipt = records[ack["records"]["receipt_id"]]
        self.assertEqual(receipt["data"]["provenance"][0]["path"], "sources/intake/sub-1/submission.json")
        # Registered through the durable stage pipeline.
        summary = store.inspect(self.root, "upload-sub-1")
        self.assertEqual(summary["stages"][0]["status"], "succeeded")
        self.assertEqual(summary["stages"][0]["evidence"]["boundary"], "receipt-committed")

    def test_submission_provenance_is_preserved_and_filename_never_fabricates_origin(self):
        ack = upload.submit(self.root, self.file("v2-final-github.com-report.txt"),
                            value(name="v2-final-github.com-report.txt"))
        self.assertEqual(ack["origin"], {"kind": "operator-supplied", "system": None,
                                         "locator": None, "version": None})
        self.assertEqual(ack["identity_basis"], "operator-supplied-bytes")
        sidecar = json.loads((self.root / "sources/intake/sub-1/submission.json").read_bytes())
        self.assertEqual(sidecar["submission_id"], "sub-1")
        self.assertEqual(sidecar["actor"], "test-runner")
        self.assertNotIn("github", json.dumps(sidecar["origin"]))
        declared = upload.submit(self.root, self.file(), value(
            "sub-2", origin_system="drive", origin_locator="files/123", origin_version="7"))
        self.assertEqual(declared["origin"]["kind"], "declared-remote")
        self.assertEqual(declared["origin"]["version"], "7")
        self.assertEqual(declared["identity_basis"], "declared-origin")
        self.assertCode("invalid_origin", upload.validate_descriptor, {
            **value(), "origin": {"kind": "operator-supplied", "system": "drive",
                                  "locator": None, "version": None}})

    def test_local_path_origin_records_relative_locator_without_remote_identity(self):
        ack = upload.submit(self.root, self.file("Report_v2.md"), value(
            name="Report_v2.md", origin_kind="local-path", origin_system="example-docs-inbox",
            origin_locator="03-CONSUMED/2026 notes/Report v2.md"))
        self.assertEqual(ack["origin"], {"kind": "local-path", "system": "example-docs-inbox",
                                         "locator": "03-CONSUMED/2026 notes/Report v2.md",
                                         "version": None})
        self.assertEqual(ack["identity_basis"], "local-path-copy")
        sidecar = json.loads((self.root / ack["original"]["path"]).with_name("submission.json").read_bytes())
        self.assertEqual(sidecar["original"]["sha256"], hashlib.sha256(TEXT).hexdigest())
        for locator in ("/abs/path.md", "../up.md", "a/./b.md", "a//b.md", "a\\b.md", None):
            with self.subTest(locator=locator):
                self.assertCode("invalid_origin", value, origin_kind="local-path",
                                origin_system="example-docs-inbox", origin_locator=locator)
        self.assertCode("invalid_origin", value, origin_kind="local-path",
                        origin_system="example-docs-inbox", origin_locator="a.md", origin_version="1")
        self.assertCode("invalid_origin", value, origin_kind="local-path", origin_locator="a.md")
        self.assertCode("invalid_origin", value, origin_kind="remote-guess",
                        origin_system="x", origin_locator="a.md")

    def test_agent_generated_origin_is_declared_in_a_v2_sidecar_and_labels_low_confidence(self):
        from tools.context_index import confidence, context_index as index
        generated = {"generator": "corpus-agent", "generated_on": "2026-05-01",
                     "source_commit": "0123abc"}
        self.assertEqual(value()["version"], 1)
        self.assertNotIn("agent_generated", value()["origin"])
        ack = upload.submit(self.root, self.file(), value(agent_generated=generated))
        self.assertEqual(ack["origin"]["agent_generated"], generated)
        sidecar_path = (self.root / ack["original"]["path"]).with_name("submission.json")
        self.assertEqual(json.loads(sidecar_path.read_bytes())["version"], 2)
        records = list(self.records().values())
        original = self.records()[ack["records"]["artifact_id"]]

        def origin():
            return confidence.declared_origin(self.root, records, original, lambda path: path, index)
        self.assertEqual(confidence.origin_reasons(origin()), [{"code": "agent-generated", "details": [
            "Generated by corpus-agent on 2026-05-01 from commit 0123abc"]}])
        sidecar_path.write_bytes(sidecar_path.read_bytes().replace(b"corpus-agent", b"someone-else"))
        with self.assertRaises(index.IndexError_):
            origin()
        for bad in ({"generator": "x", "generated_on": "May 1", "source_commit": None},
                    {"generator": "x", "generated_on": None, "source_commit": "XYZ"},
                    {"generator": "x"}, {"generator": "", "generated_on": None, "source_commit": None}):
            with self.subTest(bad=bad):
                self.assertCode("invalid_origin", value, agent_generated=bad)

    def test_agent_declaration_may_name_its_source_repository(self):
        from tools.context_index import confidence
        generated = {"generator": "agent", "generated_on": None, "source_commit": "0123abc",
                     "source_repository": "example-docs"}
        ack = upload.submit(self.root, self.file(), value(agent_generated=generated))
        self.assertEqual(ack["origin"]["agent_generated"], generated)
        origin = {"locator": "notes/a.md", "agent_generated": generated}
        self.assertEqual(confidence.origin_reasons(origin)[0]["details"],
                         ["Generated by agent from example-docs@0123abc:notes/a.md"])
        self.assertCode("invalid_origin", value, agent_generated={**generated, "source_repository": ""})

    def test_equal_bytes_from_distinct_origins_remain_distinct(self):
        first = upload.submit(self.root, self.file(), value("sub-a", origin_system="drive", origin_locator="a"))
        second = upload.submit(self.root, self.file(), value("sub-b", origin_system="mail", origin_locator="b"))
        self.assertEqual(first["original"]["sha256"], second["original"]["sha256"])
        self.assertNotEqual(first["records"]["source_id"], second["records"]["source_id"])
        self.assertNotEqual(first["records"]["receipt_id"], second["records"]["receipt_id"])
        self.assertNotEqual(first["original"]["path"], second["original"]["path"])

    def test_suffix_related_submission_ids_never_collide(self):
        first = upload.submit(self.root, self.file(), value("memo"))
        second = upload.submit(self.root, self.file(), value("memo-submission"))
        third = upload.submit(self.root, self.file(), value("m-memo"))
        ids = [set(a["records"].values()) - {None} for a in (first, second, third)]
        self.assertFalse(ids[0] & ids[1] or ids[0] & ids[2] or ids[1] & ids[2])
        self.assertEqual(second["receipt"]["state"], "committed")
        self.assertEqual(third["receipt"]["state"], "committed")

    def test_exact_retry_returns_existing_acknowledgment(self):
        first = upload.submit(self.root, self.file(), value())
        revision = catalog.status(self.root)["revision"]
        again = upload.submit(self.root, self.file(), value())
        self.assertTrue(again["existing"])
        self.assertEqual({**again, "existing": False}, first)
        self.assertEqual(catalog.status(self.root)["revision"], revision)

    def test_changed_bytes_or_descriptor_conflict_and_correction_links(self):
        first = upload.submit(self.root, self.file(), value())
        self.assertCode("submission_conflict", upload.submit, self.root, self.file(raw=b"Changed.\n"), value())
        self.assertCode("submission_conflict", upload.submit, self.root, self.file(),
                        value(origin_system="drive", origin_locator="x"))
        self.assertEqual((self.root / first["original"]["path"]).read_bytes(), TEXT)
        fixed = upload.submit(self.root, self.file(raw=b"Changed.\n"), value("sub-1-fix", correction_of="sub-1"))
        self.assertEqual(fixed["correction_of"], "sub-1")
        self.assertEqual(fixed["records"]["source_id"], first["records"]["source_id"])
        relation = self.records()[fixed["records"]["relationship_id"]]["data"]
        self.assertEqual((relation["from_id"], relation["to_id"], relation["relation"]),
                         (fixed["records"]["artifact_id"], first["records"]["artifact_id"], "version-of"))
        self.assertEqual(store.inspect(self.root, "upload-sub-1-fix")["correction_of"], "upload-sub-1")
        self.assertCode("unknown_correction_parent", upload.submit, self.root, self.file(),
                        value("sub-3", correction_of="missing"))

    def test_expected_hash_mismatch_is_refused(self):
        self.assertCode("changed_input", upload.submit, self.root, self.file(), value(expected_sha256="0" * 64))


class RefusalTests(UploadCase):
    def assertNothingStaged(self):
        self.assertEqual(store.list_requests(self.root), [])
        self.assertFalse((self.root / "sources").exists())

    def test_traversal_symlink_and_nonregular_paths_are_refused(self):
        target = self.file()
        link = self.outside / "link.txt"
        link.symlink_to(target)
        self.assertCode("unsafe_path", upload.submit, self.root, link, value())
        linked_dir = Path(self.temp.name) / "linked"
        linked_dir.symlink_to(self.outside)
        self.assertCode("unsafe_path", upload.submit, self.root, linked_dir / "notes.txt", value())
        self.assertCode("unsafe_path", upload.submit, self.root, self.outside / ".." / "outside" / "notes.txt", value())
        self.assertCode("not_regular_file", upload.submit, self.root, self.outside, value())
        fifo = self.outside / "pipe.txt"
        os.mkfifo(fifo)
        self.assertCode("not_regular_file", upload.submit, self.root, fifo, value())
        self.assertCode("missing_input", upload.submit, self.root, self.outside / "absent.txt", value())
        for name in ("../escape.txt", "sub/notes.txt", ".hidden.txt", "submission.json"):
            self.assertCode("invalid_name", value, name=name)
        self.assertNothingStaged()

    def test_text_format_admits_shared_text_like_suffixes(self):
        from tools.extraction import extract
        self.assertEqual(upload.FORMATS["text"][0], extract.TEXT_SUFFIXES)
        for index, suffix in enumerate(sorted(extract.TEXT_SUFFIXES)):
            name = "page" + suffix
            ack = upload.submit(self.root, self.file(name), value(f"sub-t{index}", name=name))
            self.assertEqual(ack["receipt"]["state"], "committed")
        self.assertCode("type_mismatch", upload.submit, self.root,
                        self.file("binary.doc", b"\xd0\xcf\x11\xe0\x00"), value("sub-bin", name="binary.doc"))
        self.assertCode("unsupported_type", value, name="app.js")
        self.assertEqual(upload.FORMATS["gemini-txt"][0], {".txt"})

    def test_unsupported_and_mismatched_types_are_refused(self):
        self.assertCode("unsupported_type", value, name="memo.pages", fmt="pages")
        self.assertCode("unsupported_type", value, name="memo.pdf", fmt="text")
        self.assertCode("type_mismatch", upload.submit, self.root, self.file("a.pdf", b"not a pdf"),
                        value(name="a.pdf", fmt="pdf"))
        self.assertCode("type_mismatch", upload.submit, self.root, self.file("a.png", b"\xff\xd8\xff"),
                        value(name="a.png", fmt="image"))
        self.assertCode("type_mismatch", upload.submit, self.root, self.file("a.txt", b"\xff\xfe"), value(name="a.txt"))
        self.assertCode("type_mismatch", upload.submit, self.root, self.file("a.odt", b"PK"),
                        value(name="a.odt", fmt="odt"))
        self.assertCode("unsupported_type", upload.submit, self.root, self.file("e.txt", b""), value(name="e.txt"))
        self.assertNothingStaged()
        buffer = io.BytesIO()
        with ZipFile(buffer, "w") as z:
            z.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        ack = upload.submit(self.root, self.file("ok.odt", buffer.getvalue()), value(name="ok.odt", fmt="odt"))
        self.assertEqual(ack["original"]["format"], "odt")
        ack = upload.submit(self.root, self.file("ok.pdf", b"%PDF-1.4\n"), value("sub-2", name="ok.pdf", fmt="pdf"))
        self.assertEqual(ack["receipt"]["state"], "committed")

    def test_file_mutated_between_inspection_and_read_is_refused(self):
        path = self.file()
        real_read = upload.read_stream

        def mutate(stream, size):
            data = real_read(stream, size)
            with open(path, "ab") as other:
                other.write(b"appended")
            return data
        with patch.object(upload, "read_stream", mutate):
            self.assertCode("changed_input", upload.submit, self.root, path, value())
        self.assertNothingStaged()

    def test_missing_or_unmarked_drop_is_never_success(self):
        self.assertCode("drop_unavailable", upload.drop_scan, self.outside / "unmounted")
        self.assertCode("drop_unavailable", upload.drop_scan, self.outside)
        self.assertCode("drop_unavailable", upload.drop_submit, self.root, self.outside)
        self.assertNothingStaged()


class RecoveryTests(UploadCase):
    def test_interrupted_copy_leaves_no_retained_file_and_retry_completes(self):
        def broken(stream, raw):
            stream.write(raw[:3])
            raise OSError("disk interrupted")
        with patch.object(upload, "write_all", broken), self.assertRaises(OSError):
            upload.submit(self.root, self.file(), value())
        directory = self.root / "sources/intake/sub-1"
        self.assertEqual(list(directory.iterdir()), [])
        # No receipt stage exists to run before retained bytes are published.
        self.assertEqual(store.list_requests(self.root), [])
        self.assertEqual(self.records(), {})
        ack = upload.submit(self.root, self.file(), value())
        self.assertFalse(ack["existing"])
        self.assertEqual(ack["receipt"]["state"], "committed")
        self.assertEqual((self.root / ack["original"]["path"]).read_bytes(), TEXT)

    def test_restart_around_commit_recovers_without_duplicate(self):
        real = catalog.submit

        def crash_after(*args, **kwargs):
            real(*args, **kwargs)
            raise SystemExit("crash after commit")
        with patch.object(catalog, "submit", crash_after), self.assertRaises(SystemExit):
            upload.submit(self.root, self.file(), value())
        self.assertEqual(store.inspect(self.root, "upload-sub-1")["stages"][0]["status"], "running")
        revision = catalog.status(self.root)["revision"]
        ack = upload.submit(self.root, self.file(), value())
        self.assertEqual(ack["receipt"]["state"], "committed")
        self.assertEqual(catalog.status(self.root)["revision"], revision)
        self.assertEqual(len(store.inspect(self.root, "upload-sub-1")["stages"][0]["attempts"]), 1)

    def test_restart_before_commit_completes_on_retry(self):
        with patch.object(runner, "run", side_effect=SystemExit("crash before run")), self.assertRaises(SystemExit):
            upload.submit(self.root, self.file(), value())
        self.assertEqual(self.records(), {})
        ack = upload.submit(self.root, self.file(), value())
        self.assertEqual(ack["receipt"]["state"], "committed")

    def test_stranded_uncommitted_upload_has_linked_replacement(self):
        with patch.object(runner, "run", side_effect=SystemExit("crash before run")), self.assertRaises(SystemExit):
            upload.submit(self.root, self.file(), value("sub-a"))
        self.assertCode("correction_parent_pending", upload.submit, self.root,
                        self.file(), value("sub-a-fix", correction_of="sub-a"))
        upload.submit(self.root, self.file(name="other.txt"), value("sub-b", name="other.txt"))
        # Its outdated pin alone now rebases; a durable refusal still strands it.
        with patch.object(runner.adapters.catalog, "submit",
                          side_effect=catalog.CatalogError("refused")):
            stranded = upload.submit(self.root, self.file(), value("sub-a"))
        self.assertEqual(stranded["receipt"]["state"], "blocked")
        fixed = upload.submit(self.root, self.file(), value("sub-a-fix", correction_of="sub-a"))
        self.assertEqual(fixed["receipt"]["state"], "committed")
        self.assertEqual(fixed["correction_of"], "sub-a")
        self.assertIsNone(fixed["records"]["relationship_id"])
        self.assertEqual(store.inspect(self.root, "upload-sub-a-fix")["correction_of"], "upload-sub-a")
        records = self.records()
        self.assertNotIn(stranded["records"]["receipt_id"], records)
        self.assertNotEqual(fixed["records"]["source_id"], stranded["records"]["source_id"])
        self.assertEqual(upload.submit(self.root, self.file(), value("sub-a"))["receipt"]["state"], "blocked")

    def test_duplicate_concurrent_submissions_produce_one_receipt(self):
        path = self.file()
        results, errors = [], []

        def worker():
            try:
                results.append(upload.submit(self.root, path, value()))
            except Exception as error:  # pragma: no cover - surfaced below
                errors.append(error)
        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(r["existing"] for r in results), [False, True, True, True])
        self.assertEqual(len({r["records"]["receipt_id"] for r in results}), 1)
        receipts = [r for r in self.records().values() if r["kind"] == "receipt"]
        self.assertEqual(len(receipts), 1)

    def test_blocked_receipt_is_reported_without_claiming_success(self):
        catalog.submit(self.root, [{"id": "S1", "kind": "source", "data": {"category": "artifact", "provenance": []}}],
                       actor="test-runner", request_id="other", reason="Advance state",
                       expected_state=catalog.status(self.root)["state_token"])
        with patch.object(upload, "catalog_view", return_value=({"state_token": "0" * 64}, upload.Taken(highest={"S": 1, "D": 0}))):
            ack = upload.submit(self.root, self.file(), value())
        self.assertEqual(ack["receipt"]["state"], "blocked")
        self.assertIn("code", ack["receipt"])
        self.assertFalse(ack["processing"]["qualified"])


    def test_public_existing_destinations_are_refused(self):
        directory = self.root / "sources/intake/sub-1"
        directory.mkdir(parents=True, mode=0o755)
        directory.chmod(0o755)
        self.assertCode("not_private", upload.submit, self.root, self.file(), value())
        directory.chmod(0o700)
        (directory / "notes.txt").write_bytes(TEXT)
        (directory / "notes.txt").chmod(0o644)
        self.assertCode("not_private", upload.submit, self.root, self.file(), value())
        self.assertEqual(store.list_requests(self.root), [])


class DropTests(UploadCase):
    def drop(self):
        drop = self.outside / "drop"
        drop.mkdir()
        (drop / upload.DROP_MARKER).write_text("")
        return drop

    def describe(self, drop, name, raw, sid):
        (drop / name).write_bytes(raw)
        described = value(sid, name=name)
        (drop / (name + upload.DESCRIPTOR_SUFFIX)).write_text(json.dumps(described))

    def test_scan_is_discovery_and_submit_is_explicit(self):
        drop = self.drop()
        self.describe(drop, "a.txt", TEXT, "drop-a")
        (drop / "b.txt").write_bytes(TEXT)
        (drop / "c.txt").symlink_to(drop / "a.txt")
        before = sorted(p.name for p in drop.iterdir())
        scan = upload.drop_scan(drop)
        self.assertEqual([(e["name"], e["state"]) for e in scan["entries"]],
                         [("a.txt", "ready"), ("b.txt", "refused"), ("c.txt", "refused")])
        self.assertEqual(scan["entries"][1]["code"], "missing_descriptor")
        self.assertEqual(store.list_requests(self.root), [])
        result = upload.drop_submit(self.root, drop)
        self.assertEqual(result["submitted"], 1)
        self.assertEqual(result["entries"][0]["acknowledgment"]["receipt"]["state"], "committed")
        self.assertEqual(sorted(p.name for p in drop.iterdir()), before)
        again = upload.drop_submit(self.root, drop)
        self.assertTrue(again["entries"][0]["acknowledgment"]["existing"])

    def test_cli_submit_and_drop_commands(self):
        path = self.file()
        out = io.StringIO()
        with patch("sys.stdout", out):
            code = cli.main(["--root", str(self.root), "submit-file", str(path), "--submission-id", "cli-1",
                             "--format", "text", "--actor", "test-runner", "--reason", "CLI test"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["receipt"]["state"], "committed")
        out = io.StringIO()
        with patch("sys.stdout", out):
            code = cli.main(["--root", str(self.root), "drop-scan", "--drop", str(self.outside / "missing")])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue()), {"error": "drop_unavailable"})


if __name__ == "__main__":
    unittest.main()
