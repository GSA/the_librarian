"""Portable whole-instance backup: create, verify, inspect and restore into a new path (Kata t09t)."""
from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

from tests.support import WorkspaceCase, clone_release
from tests.test_intake import request
from tests.test_intake_archives import make_zip
from tests.test_review_event_memo import add
from tools import instance_backup as backup
from tools import policy
from tools.catalog import catalog_store as catalog
from tools.intake import cohort_archives, store as ledger
from tools.review_events import corrections, event_store as events, learnings, validity
from tests import test_workspace

MEMBER = b"# Member\n\nMemberOnlyToken lives inside an archive.\n"


def tar_names(path):
    with tarfile.open(path, "r:gz") as tar:
        return tar.getnames()


def read_tar(path):
    with tarfile.open(path, "r:gz") as tar:
        return {m.name: (m, tar.extractfile(m).read() if m.isfile() else None) for m in tar.getmembers()}


def rewrite(source, target, edit):
    """Copy a backup tarball through ``edit(members)``, which may drop, add or change ``(info, data)`` pairs."""
    with tarfile.open(source, "r:gz") as old:
        members = [(m, old.extractfile(m).read() if m.isfile() else None) for m in old.getmembers()]
    members = edit(members)
    with tarfile.open(target, "w:gz") as new:
        for info, data in members:
            new.addfile(info, io.BytesIO(data) if data is not None else None)


class BackupCase(WorkspaceCase):
    """A real instance: catalog, review events, corrections, learnings, ledger, extraction, selection and an archive."""
    selected_text = test_workspace.WorkspaceTests.selected_text

    def setUp(self):
        super().setUp()
        self.prepared = self.selected_text()
        events.initialize(self.root)
        add(self.root, 0)
        corrections.initialize(self.root)
        learnings.initialize(self.root)
        validity.initialize(self.root)
        ledger.initialize(self.root)
        ledger.stage(self.root, request("req-backup-1"))
        self.outside = tempfile.TemporaryDirectory()  # backups, inbox and restored kits live outside the instance
        self.addCleanup(self.outside.cleanup)
        self.elsewhere = Path(self.outside.name)
        inbox = self.elsewhere / "inbox"
        inbox.mkdir()
        (inbox / "bundle.zip").write_bytes(make_zip([("docs/member.md", MEMBER), ("note.txt", b"plain\n")]))
        cohort_archives.expand(self.root, inbox, apply=True)
        self.archives = self.root / ".local/intake/archives"
        self.expansion = next(p for p in self.archives.iterdir() if p.is_dir())
        findings = self.root / ".local/intake/findings/D1/run"
        findings.mkdir(parents=True)
        (findings / "f.json").write_text('{"findings": []}')
        (self.root / "config/policy.local.json").write_text("{}")
        (self.root / "config/evals.local.json").write_text('{"cases": []}')
        for private in ("config/policy.local.json", "config/evals.local.json"):
            os.chmod(self.root / private, 0o600)
        policy.record_instance_binding(self.root)
        (self.root / "human-dropbox").mkdir()
        (self.root / "human-dropbox/drop.txt").write_text("dropped\n")
        self.out = self.elsewhere / "out"
        self.out.mkdir()
        self.prefix = self.out / "instance"

    def create(self, **options):
        return backup.create(self.root, self.prefix, **options)

    def tar(self):
        return self.out / "instance.tar.gz"

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = backup.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def refuses(self, code, prefix=None):
        with self.assertRaises(backup.InstanceBackupError) as raised:
            backup.verify(prefix or self.prefix)
        self.assertEqual(raised.exception.code, code)

    def tampered(self, name, edit):
        """A copy of the backup, edited, with matching checksum and sidecars so only the edit is wrong."""
        target = self.out / name
        rewrite(self.tar(), self.out / (name + ".tar.gz"), edit)
        digest = hashlib.sha256((self.out / (name + ".tar.gz")).read_bytes()).hexdigest()
        outer = json.loads((self.out / "instance.manifest.json").read_text())
        outer["tarball"] = {"name": name + ".tar.gz", "bytes": (self.out / (name + ".tar.gz")).stat().st_size,
                            "sha256": digest}
        (self.out / (name + ".tar.gz.sha256")).write_text(f"{digest}  {name}.tar.gz\n")
        (self.out / (name + ".manifest.json")).write_text(json.dumps(outer))
        return target


class CreateTests(BackupCase):
    def test_writes_tarball_checksum_and_manifest_with_private_modes(self):
        manifest = self.create()
        for name in ("instance.tar.gz", "instance.tar.gz.sha256", "instance.manifest.json"):
            self.assertEqual(stat.S_IMODE((self.out / name).stat().st_mode), 0o600, name)
        digest = hashlib.sha256(self.tar().read_bytes()).hexdigest()
        self.assertEqual((self.out / "instance.tar.gz.sha256").read_text(), f"{digest}  instance.tar.gz\n")
        self.assertEqual(json.loads((self.out / "instance.manifest.json").read_text()), manifest)
        self.assertEqual(manifest["tarball"]["sha256"], digest)
        self.assertTrue(manifest["searchable_restore_ready"])
        self.assertTrue(manifest["archive_deletion_safe"])
        self.assertEqual(manifest["options"], {"exclude_archive_members": False})

    def test_stores_are_verified_snapshots_with_their_revisions(self):
        manifest = self.create()
        stores = {entry["name"]: entry for entry in manifest["stores"]}
        self.assertEqual(set(stores), {"catalog", "review-events", "claim-corrections", "agent-learnings", "document-validity",
                                "intake-ledger"})
        self.assertEqual(stores["catalog"]["revision"], catalog.status(self.root)["revision"])
        self.assertEqual(stores["review-events"]["revision"], events.status(self.root)["revision"])
        self.assertEqual(stores["claim-corrections"]["revision"], 0)
        self.assertEqual((stores["agent-learnings"]["revision"], stores["agent-learnings"]["records"]), (0, 0))
        self.assertEqual((stores["document-validity"]["revision"], stores["document-validity"]["records"]), (0, 0))
        self.assertEqual(stores["intake-ledger"]["records"], 1)
        members = read_tar(self.tar())
        for entry in stores.values():
            data = members[entry["path"]][1]
            self.assertEqual((hashlib.sha256(data).hexdigest(), len(data)), (entry["sha256"], entry["bytes"]))
            self.assertTrue(data.startswith(b"SQLite format 3\0"))

    def test_the_archive_holds_no_live_wal_journal_lock_or_store_backup_files(self):
        self.create()
        names = list(read_tar(self.tar()))
        for name in names:
            self.assertFalse(name.endswith(("-wal", "-shm", "-journal", ".lock", ".partial")), name)
            self.assertNotIn("/backups/", name)
        self.assertIn(".local/catalog/catalog.sqlite3", names)

    def test_retained_state_is_archived_and_the_derived_index_is_not(self):
        manifest = self.create()
        names = set(read_tar(self.tar()))
        rendition = self.prepared["rendition"]
        self.assertTrue({rendition, "sources/notes.txt", "documents/README.md", "human-dropbox/drop.txt",
                         "config/policy.local.json", "config/evals.local.json", "config/selection.json",
                         ".local/intake/findings/D1/run/f.json", ".local/instance.json",
                         f".local/intake/archives/{self.expansion.name}/manifest.json",
                         f".local/intake/archives/{self.expansion.name}/members/docs/member.md"} <= names)
        self.assertFalse([n for n in names if "index.sqlite3" in n])
        sections = manifest["sections"]
        self.assertEqual(sections["archives"]["files"], 3)  # manifest and two members
        self.assertGreater(sections["extractions"]["files"], 0)
        self.assertEqual(manifest["totals"]["files"], sum(s["files"] for s in sections.values()))
        self.assertEqual(manifest["totals"]["bytes"], sum(s["bytes"] for s in sections.values()))

    def test_environment_secret_and_transient_files_are_excluded_and_counted(self):
        for name, raw in (("sources/.venv-tools/pyvenv.cfg", b"x"), ("sources/pkg/__pycache__/m.pyc", b"x"),
                          ("sources/.env", b"KEY=1"), ("sources/id_rsa", b"k"), ("sources/cert.pem", b"k"),
                          ("sources/.upload.%s.partial" % (b"a" * 32).decode(), b"x"),
                          ("sources/tokens.md", b"a document about tokens\n")):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        (self.root / "config/secrets.local.json").write_text("{}")
        (self.root / "config/credentials.json").write_text("{}")
        (self.root / "sources/link").symlink_to("notes.txt")
        (self.root / "data/extractions/.local/work").mkdir()
        (self.root / "data/extractions/.local/work/tmp").write_text("run")
        manifest = self.create()
        names = set(read_tar(self.tar()))
        self.assertIn("sources/tokens.md", names)  # a document, not a credential file
        self.assertIn("config/secrets.local.json", names)  # not a well-known credential name
        for excluded in ("sources/.env", "sources/id_rsa", "sources/cert.pem", "sources/link",
                         "data/extractions/.local/work/tmp"):
            self.assertNotIn(excluded, names)
        self.assertFalse([n for n in names if "__pycache__" in n or ".venv" in n or n.endswith(".partial")])
        excluded = manifest["excluded"]
        self.assertEqual((excluded["secret_files"], excluded["environment_directories"], excluded["symlinks"]),
                         (3, 2, 1))
        self.assertGreaterEqual(excluded["transient_entries"], 3)  # upload partial, work directory, locks

    def test_manifest_and_output_are_body_free(self):
        self.create()
        text = (self.out / "instance.manifest.json").read_text()
        for body in ("MemberOnlyToken", "Synthetic", "first", "dropped"):
            self.assertNotIn(body, text)
        code, out, err = self.cli("create", "--output", str(self.out / "second"))
        self.assertEqual((code, err), (0, ""))
        for body in ("MemberOnlyToken", "dropped"):
            self.assertNotIn(body, out)

    def test_the_backup_does_not_modify_the_instance_files_it_archives(self):
        def tree():
            return {p.relative_to(self.root).as_posix(): (p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
                    for p in sorted(self.root.rglob("*")) if p.is_file() and "/backups/" not in p.as_posix()
                    and "/.local/" not in p.as_posix().replace(str(self.root), "")}
        before = tree()
        self.create()
        self.assertEqual(tree(), before)

    def test_ledger_is_captured_online_without_copying_its_live_files(self):
        db = ledger.locations(self.root)[2]
        sentinel = db.with_name(db.name + "-wal")
        sentinel.write_bytes(b"not a real wal")
        os.chmod(sentinel, 0o600)
        manifest = self.create()
        self.assertNotIn(sentinel.relative_to(self.root).as_posix(), read_tar(self.tar()))
        entry = next(e for e in manifest["stores"] if e["name"] == "intake-ledger")
        self.assertEqual(entry["kind"], "operational")

    def test_a_corrupt_ledger_is_refused_and_nothing_is_published(self):
        real = backup._online_backup

        def corrupt(connection, target):
            real(connection, target)
            target.execute("PRAGMA writable_schema=ON")
            target.execute("UPDATE sqlite_master SET rootpage=999 WHERE name='requests'")
            target.commit()

        with mock.patch.object(backup, "_online_backup", corrupt), self.assertRaises(backup.InstanceBackupError):
            self.create()
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), [])

    def test_refuses_to_overwrite_or_write_inside_the_instance_or_through_a_symlink(self):
        self.create()
        with self.assertRaises(backup.InstanceBackupError) as raised:
            self.create()
        self.assertEqual(raised.exception.code, "output-exists")
        with self.assertRaises(backup.InstanceBackupError) as raised:
            backup.create(self.root, self.root / "inside")
        self.assertEqual(raised.exception.code, "output-inside-instance")
        link = self.out / "link"
        link.symlink_to(self.out, target_is_directory=True)
        with self.assertRaises(backup.InstanceBackupError) as raised:
            backup.create(self.root, link / "x")
        self.assertEqual(raised.exception.code, "unsafe-output")

    def test_a_file_changing_while_archived_is_refused(self):
        real = backup._Reader.read
        target = self.root / "sources/notes.txt"

        def racing(reader, size=-1):
            data = real(reader, size)
            if data.startswith(b"first"):
                target.write_bytes(target.read_bytes() + b"more")
            return data
        with mock.patch.object(backup._Reader, "read", racing):
            with self.assertRaises(backup.InstanceBackupError) as raised:
                self.create()
        self.assertEqual(raised.exception.code, "changed-during-backup")
        self.assertEqual(list(self.out.iterdir()), [])

    def test_optional_stores_are_skipped_when_not_initialized(self):
        for path in (corrections.locations(self.root)[0], learnings.locations(self.root)[0],
                     validity.locations(self.root)[0]):
            __import__("shutil").rmtree(path)
        manifest = self.create()
        self.assertEqual({e["name"] for e in manifest["stores"]},
                         {"catalog", "review-events", "intake-ledger"})
        backup.verify(self.prefix)

    def test_a_competing_create_cannot_replace_a_published_backup(self):
        first = self.create()
        before = {name: (self.out / name).read_bytes() for name in
                  ("instance.tar.gz", "instance.tar.gz.sha256", "instance.manifest.json")}
        # Both creators passed the up-front existence check; the loser must not clobber the winner.
        with mock.patch.object(backup.os.path, "lexists", return_value=False):
            with self.assertRaises(backup.InstanceBackupError) as raised:
                self.create()
        self.assertEqual(raised.exception.code, "output-exists")
        self.assertEqual(before, {name: (self.out / name).read_bytes() for name in before})
        self.assertEqual(backup.verify(self.prefix)["tarball"]["sha256"], first["tarball"]["sha256"])
        self.assertEqual([p.name for p in self.out.iterdir() if p.name.startswith(".")], [])

    def test_an_extractions_home_inside_a_content_root_is_archived_once(self):
        layout = dict(backup._layout(self.root), extractions="sources/nested-extractions")
        nested = self.root / layout["extractions"]
        nested.mkdir()
        (nested / "page.md").write_text("extracted\n")
        with mock.patch.object(backup, "_layout", return_value=layout):
            manifest = self.create()
        self.assertEqual(manifest["sections"]["extractions"]["files"], 1)
        names = tar_names(self.tar())
        self.assertEqual(names.count("sources/nested-extractions/page.md"), 1)
        backup.verify(self.prefix)

    def test_a_selection_manifest_inside_a_content_root_is_archived_once(self):
        layout = dict(backup._layout(self.root), selection_manifest="documents/selection.json")
        original = self.root / backup._layout(self.root)["selection_manifest"]
        (self.root / layout["selection_manifest"]).write_bytes(original.read_bytes())
        with mock.patch.object(backup, "_layout", return_value=layout):
            manifest = self.create()
        self.assertEqual(manifest["sections"]["selection"]["files"], 1)
        names = tar_names(self.tar())
        self.assertEqual(names.count("documents/selection.json"), 1)
        backup.verify(self.prefix)

    def test_a_storage_root_override_is_followed(self):
        # An instance whose extractions home moved still archives it (layout comes from the policy).
        self.assertEqual(backup._layout(self.root)["extractions"], policy.storage_roots(self.root)["extractions_home"])

    def test_a_catalog_with_identity_map_rows_still_backs_up_and_verifies(self):
        from tests.fake_docbank import FakeDocBank
        from tools.substrate import identity_map
        bank = FakeDocBank("A")
        raw = (self.root / "sources/notes.txt").read_bytes()
        identity_map.bind(self.root, bank, "A-input", bank.put_unchecked(raw))
        self.assertEqual(len(identity_map.bindings(self.root)), 1)
        self.create()
        self.assertTrue(backup.verify(self.prefix)["ok"])


class ReadinessTests(BackupCase):
    def test_excluding_archive_members_is_recorded_and_makes_deletion_unsafe(self):
        manifest = self.create(exclude_archive_members=True)
        self.assertTrue(manifest["searchable_restore_ready"])
        self.assertFalse(manifest["archive_deletion_safe"])
        self.assertEqual(manifest["options"], {"exclude_archive_members": True})
        self.assertEqual(manifest["excluded"]["archive_member_files"], 2)
        self.assertEqual(manifest["excluded"]["archive_member_bytes"], len(MEMBER) + len(b"plain\n"))
        self.assertEqual(manifest["readiness"]["archive_deletion_blockers"], ["archive-members-excluded"])
        names = set(read_tar(self.tar()))
        self.assertIn(f".local/intake/archives/{self.expansion.name}/manifest.json", names)
        self.assertFalse([n for n in names if "/members/" in n])
        self.assertTrue(backup.verify(self.prefix)["searchable_restore_ready"])

    def test_without_expanded_archives_deletion_is_vacuously_safe(self):
        import shutil
        shutil.rmtree(self.archives)
        manifest = self.create()
        self.assertTrue(manifest["archive_deletion_safe"])
        self.assertEqual(manifest["readiness"]["archives"], 0)

    def test_a_missing_selected_extraction_blocks_searchable_restore(self):
        (self.root / self.prepared["rendition"]).unlink()
        manifest = self.create()
        self.assertFalse(manifest["searchable_restore_ready"])
        self.assertIn("selected-extraction-missing", manifest["readiness"]["searchable_blockers"])
        self.assertTrue(backup.verify(self.prefix)["searchable_restore_ready"] is False)
        code, _, _ = self.cli("verify", str(self.prefix), "--require-searchable")
        self.assertEqual(code, 1)
        self.assertEqual(self.cli("verify", str(self.prefix))[0], 0)

    def test_a_missing_selected_document_or_pinned_original_blocks_searchable_restore(self):
        (self.root / "sources/notes.txt").unlink()
        manifest = self.create()
        self.assertIn("selected-retained-file-missing", manifest["readiness"]["searchable_blockers"])
        (self.root / "documents/README.md").unlink()
        self.assertIn("selected-document-missing", self.create_again()["readiness"]["searchable_blockers"])

    def create_again(self):
        return backup.create(self.root, self.out / "again")

    def test_a_missing_or_altered_archive_member_blocks_deletion_safety(self):
        (self.expansion / "members/docs/member.md").write_bytes(b"changed")
        manifest = self.create()
        self.assertFalse(manifest["archive_deletion_safe"])
        self.assertEqual(manifest["readiness"]["differing_archive_members"], 1)
        (self.expansion / "members/note.txt").unlink()
        manifest = self.create_again()
        self.assertEqual(manifest["readiness"]["missing_archive_members"], 1)
        self.assertIn("archive-members-missing", manifest["readiness"]["archive_deletion_blockers"])

    def test_a_symlink_in_the_archive_store_blocks_deletion_safety(self):
        (self.archives / "stray").symlink_to(self.expansion, target_is_directory=True)
        manifest = self.create()
        self.assertFalse(manifest["archive_deletion_safe"])
        self.assertIn("archive-symlinks-skipped", manifest["readiness"]["archive_deletion_blockers"])

    def test_a_missing_authority_store_of_a_bound_instance_is_refused(self):
        import shutil
        shutil.rmtree(events.locations(self.root)[0])
        code, _, err = self.cli("create", "--output", str(self.prefix))
        self.assertEqual(code, 1)
        self.assertIn("review-event authority store", err)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_an_unbound_instance_without_review_events_is_backed_up_but_not_searchable_ready(self):
        import shutil
        shutil.rmtree(events.locations(self.root)[0])
        (self.root / ".local/instance.json").unlink()
        manifest = self.create()
        self.assertFalse(manifest["searchable_restore_ready"])
        self.assertIn("review-events-store-missing", manifest["readiness"]["searchable_blockers"])
        self.assertTrue(backup.verify(self.prefix)["ok"])


class VerifyTests(BackupCase):
    def setUp(self):
        super().setUp()
        self.manifest = self.create()

    def test_a_sound_backup_verifies_and_reports_flags_and_revisions(self):
        result = backup.verify(self.prefix)
        self.assertTrue(result["ok"] and result["searchable_restore_ready"] and result["archive_deletion_safe"])
        self.assertEqual({s["name"]: s["revision"] for s in result["stores"]}["catalog"],
                         catalog.status(self.root)["revision"])
        self.assertEqual(backup.verify(self.out / "instance.tar.gz")["tarball"], self.manifest["tarball"])
        code, out, err = self.cli("verify", str(self.prefix), "--require-searchable",
                                  "--require-archive-deletion-safe")
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(json.loads(out)["ok"])

    def test_verify_never_touches_the_instance(self):
        # Verify from a prefix whose instance directory no longer exists.
        import shutil
        before = self.tar().stat().st_mtime_ns
        shutil.rmtree(self.root)
        self.assertTrue(backup.verify(self.prefix)["ok"])
        self.assertEqual(self.tar().stat().st_mtime_ns, before)

    def test_a_modified_tarball_fails_the_sha256_check(self):
        raw = bytearray(self.tar().read_bytes())
        raw[len(raw) // 2] ^= 0xFF
        self.tar().write_bytes(bytes(raw))
        self.refuses("tarball-hash-mismatch")

    def test_a_wrong_or_missing_checksum_or_manifest_is_refused(self):
        (self.out / "instance.tar.gz.sha256").write_text(f"{'0' * 64}  instance.tar.gz\n")
        self.refuses("tarball-hash-mismatch")
        (self.out / "instance.tar.gz.sha256").write_text("garbage\n")
        self.refuses("checksum-file-invalid")
        (self.out / "instance.manifest.json").unlink()
        self.refuses("backup-file-missing")

    def test_a_sidecar_manifest_that_disagrees_with_the_embedded_one_is_refused(self):
        sidecar = self.out / "instance.manifest.json"
        outer = json.loads(sidecar.read_text())
        outer["archive_deletion_safe"] = not outer["archive_deletion_safe"]
        sidecar.write_text(json.dumps(outer))
        self.refuses("manifest-mismatch")

    def test_unsafe_entry_names_and_types_are_refused(self):
        def add_entry(name, kind=tarfile.REGTYPE, link=""):
            def edit(members):
                info = tarfile.TarInfo(name)
                info.type, info.linkname, info.mode = kind, link, 0o600
                info.size = 1 if kind == tarfile.REGTYPE else 0
                return [*members[:1], (info, b"x" if kind == tarfile.REGTYPE else None), *members[1:]]
            return edit
        cases = {"../escape": ("unsafe-entry-name", tarfile.REGTYPE), "/abs": ("unsafe-entry-name", tarfile.REGTYPE),
                 "a/../b": ("unsafe-entry-name", tarfile.REGTYPE), "a//b": ("unsafe-entry-name", tarfile.REGTYPE),
                 "a\\b": ("unsafe-entry-name", tarfile.REGTYPE)}
        for number, (name, (code, kind)) in enumerate(cases.items()):
            with self.subTest(name=name):
                prefix = self.tampered(f"evil{number}", add_entry(name, kind))
                self.refuses(code, prefix)
        for number, kind in enumerate((tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE)):
            with self.subTest(kind=kind):
                prefix = self.tampered(f"link{number}", add_entry("sources/x", kind, "/etc/passwd"))
                self.refuses("unexpected-entry-type", prefix)

    def test_an_executable_or_setuid_entry_is_refused(self):
        def edit(members):
            info, data = members[3]
            info.mode = 0o4755
            return members
        self.refuses("unsafe-entry-mode", self.tampered("mode", edit))

    def test_a_changed_file_fails_even_when_the_archive_is_otherwise_well_formed(self):
        def edit(members):
            return [(info, b"X" + data[1:] if info.name == "sources/notes.txt" else data) for info, data in members]
        self.refuses("listing-mismatch", self.tampered("changed", edit))

    def test_a_dropped_selected_extraction_is_refused_as_a_mismatch_with_the_recorded_flags(self):
        rendition = self.prepared["rendition"]
        prefix = self.tampered("dropped", lambda members: [m for m in members if m[0].name != rendition])
        self.refuses("listing-mismatch", prefix)

    def test_flags_that_do_not_match_the_archive_are_refused(self):
        def forge(members):
            result = []
            for info, data in members:
                if info.name == backup.MANIFEST:
                    value = json.loads(data)
                    value["searchable_restore_ready"] = not value["searchable_restore_ready"]
                    data = json.dumps(value).encode()
                    info.size = len(data)
                result.append((info, data))
            return result
        self.refuses("readiness-flag-mismatch", self.tampered("flags", forge))

    def test_an_embedded_snapshot_that_is_corrupt_or_replaced_is_refused(self):
        path = ".local/review-events/events.sqlite3"
        entry = next(e for e in self.manifest["stores"] if e["name"] == "review-events")

        def edit_with(change):
            def edit(members):
                out = []
                for info, data in members:
                    if info.name == path:
                        data = change(data)
                    out.append((info, data))
                return out
            return edit
        # Same length, different bytes: the snapshot hash recorded in the header no longer matches.
        flipped = lambda data: data[:-1] + bytes([data[-1] ^ 1])  # noqa: E731
        self.refuses("listing-mismatch", self.tampered("flip", edit_with(flipped)))
        self.assertEqual(entry["application_id"], 0x4C524556)

    def test_embedded_snapshot_integrity_and_identity_are_checked_independently_of_hashes(self):
        # Rebuild a consistent archive whose ledger snapshot is another database entirely.
        wrong = io.BytesIO()
        scratch = Path(tempfile.mkdtemp(dir=self.out)) / "x.sqlite3"
        with closing(sqlite3.connect(scratch)) as db:
            db.execute("CREATE TABLE t(x)")
            db.commit()
        data = scratch.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        wrong.write(data)

        def edit(members):
            out = []
            for info, payload in members:
                if info.name == ".local/catalog/catalog.sqlite3":
                    payload, info.size = data, len(data)
                elif info.name == backup.FILES:
                    rows = [json.loads(line) for line in payload.decode().splitlines()]
                    for row in rows:
                        if row["path"] == ".local/catalog/catalog.sqlite3":
                            row.update(sha256=digest, bytes=len(data))
                    payload = ("\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n").encode()
                    info.size = len(payload)
                elif info.name in (backup.HEADER, backup.MANIFEST):
                    value = json.loads(payload)
                    for store in value["stores"]:
                        if store["name"] == "catalog":
                            store.update(sha256=digest, bytes=len(data))
                    payload = json.dumps(value).encode()
                    info.size = len(payload)
                out.append((info, payload))
            return out
        self.refuses("store-identity", self.tampered("wrongdb", edit))

    def test_a_retired_backup_with_a_vault_section_fails_as_no_longer_supported(self):
        def name_a_vault(members):
            out = []
            for info, data in members:
                if info.name in (backup.HEADER, backup.MANIFEST):
                    value = json.loads(data)
                    value.update(schema="librarian-instance-backup/2", vault={"backend": "docbank", "files": 0})
                    data = json.dumps(value).encode()
                    info.size = len(data)
                out.append((info, data))
            return out
        prefix = self.tampered("vault", name_a_vault)
        self.refuses("vault-backup-no-longer-supported", prefix)
        outer = json.loads((self.out / "vault.manifest.json").read_text())
        outer.update(schema="librarian-instance-backup/2", vault={"backend": "docbank"})
        (self.out / "vault.manifest.json").write_text(json.dumps(outer))
        self.refuses("vault-backup-no-longer-supported", prefix)

    def test_a_truncated_or_non_gzip_tarball_is_refused(self):
        raw = self.tar().read_bytes()
        for name, data in (("truncated", raw[:len(raw) // 2]), ("garbage", b"not a tarball")):
            target = self.out / f"{name}.tar.gz"
            target.write_bytes(data)
            digest = hashlib.sha256(data).hexdigest()
            (self.out / f"{name}.tar.gz.sha256").write_text(f"{digest}  {name}.tar.gz\n")
            outer = json.loads((self.out / "instance.manifest.json").read_text())
            outer["tarball"] = {"name": target.name, "bytes": len(data), "sha256": digest}
            (self.out / f"{name}.manifest.json").write_text(json.dumps(outer))
            with self.subTest(name=name):
                self.refuses("tarball-unreadable", self.out / name)

    def test_inspect_prints_the_manifest_without_reading_the_tarball(self):
        self.tar().write_bytes(b"x")  # inspect does not hash the tarball
        result = backup.inspect(self.prefix)
        self.assertFalse(result["verified"])
        self.assertEqual(result["stores"], self.manifest["stores"])
        code, out, _ = self.cli("inspect", str(self.prefix))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["totals"], self.manifest["totals"])
        self.assertNotIn("MemberOnlyToken", out)

    def test_errors_are_one_line_codes(self):
        code, out, err = self.cli("verify", str(self.out / "missing"))
        self.assertEqual((code, out, err), (1, "", "instance-backup: backup-file-missing\n"))


class RoundTripTests(BackupCase):
    """The acceptance path: restore into a new toolkit checkout and make it searchable again."""

    def run_in(self, kit, *args, check=True):
        result = subprocess.run([sys.executable, *args], cwd=kit, capture_output=True, text=True)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout[-500:])
        return result

    def restore(self, prefix, kit):
        clone_release(kit)
        with tarfile.open(prefix.with_name(prefix.name + ".tar.gz"), "r:gz") as tar:
            members = [m for m in tar.getmembers() if not m.name.startswith(backup.META)]
            tar.extractall(kit, members=members, filter="tar")  # keeps the 0700 store homes (data would apply the umask)

    def test_a_backup_restores_into_a_new_path_and_is_searchable(self):
        self.create()
        self.assertTrue(backup.verify(self.prefix)["ok"])
        kit = self.elsewhere / "restored"
        self.restore(self.prefix, kit)
        self.assertFalse((kit / "tools/context_index/.local/index.sqlite3").exists())
        self.run_in(kit, "-m", "tools.context_index.context_index", "build")
        relocated = json.loads(self.run_in(kit, "-m", "tools.initialize", "--relocate").stdout)
        self.assertEqual(relocated["intake"]["updated_requests"], 1)
        audit = self.run_in(kit, "-m", "tools.store_audit", "--root", str(kit))
        report = json.loads(audit.stdout)
        self.assertTrue(report["ok"], report)
        self.assertEqual({s["store"] for s in report["stores"]},
                         {"catalog", "review-events", "claim-corrections", "agent-learnings", "document-validity",
                                "intake-ledger"})
        integrity = json.loads(self.run_in(kit, "-m", "tools.context_index.integrity",
                                           "--root", str(kit), "audit").stdout)
        self.assertEqual((integrity["clean"], integrity["mismatches"]), (True, 0))
        self.assertGreaterEqual(integrity["checked"], 2)
        found = json.loads(self.run_in(kit, "-m", "tools.context_index.context_index", "search", "first").stdout)
        self.assertTrue(found["hits"])
        self.assertEqual(ledger.inspect(kit, "req-backup-1")["correlation_id"], "req-backup-1")
        self.assertEqual(catalog.status(kit)["state_token"], catalog.status(self.root)["state_token"])
        member = kit / ".local/intake/archives" / self.expansion.name / "members/docs/member.md"
        self.assertEqual(member.read_bytes(), MEMBER)

    def test_restoring_over_the_live_instance_files_is_not_what_verify_does(self):
        # The restored ledger is bound to its original host path until relocated (documented restore step).
        self.create()
        kit = self.elsewhere / "restored-unrelocated"
        self.restore(self.prefix, kit)
        with self.assertRaises(ledger.IntakeError):
            ledger.inspect(kit, "req-backup-1")

    def test_a_backup_without_extractions_would_not_build_but_this_one_cannot_be_ready_that_way(self):
        # The r49h drill: a backup missing the extractions cannot build an index, and says so up front.
        (self.root / self.prepared["rendition"]).unlink()
        manifest = self.create()
        self.assertFalse(manifest["searchable_restore_ready"])
        kit = self.elsewhere / "restored-missing"
        self.restore(self.prefix, kit)
        built = self.run_in(kit, "-m", "tools.context_index.context_index", "build", check=False)
        self.assertNotEqual(built.returncode, 0)


class CommandLineTests(unittest.TestCase):
    def test_an_uninitialized_instance_is_refused_without_a_traceback(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as out:
            result = subprocess.run([sys.executable, "-m", "tools.instance_backup", "--root", root, "create",
                                     "--output", f"{out}/x"], capture_output=True, text=True,
                                    cwd=Path(__file__).resolve().parents[1])
            self.assertEqual(os.listdir(out), [])
            self.assertEqual(result.returncode, 1)
            self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
