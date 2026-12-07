"""Read-only hash manifest of a legacy source tree, joined to catalog receipts (Kata j5wh)."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

from tools import policy, retirement
from tools.catalog import catalog_store as catalog
from tools.intake import cohort, cohort_archives, store
from tests.test_intake_archives import make_zip


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def snapshot(*roots):
    """Path -> (mode, size, mtime_ns, sha256) of every file and link below the roots."""
    result = {}
    for root in roots:
        for path in sorted(Path(root).rglob("*")):
            info = path.lstat()
            body = None if path.is_symlink() or path.is_dir() else digest(path.read_bytes())
            result[str(path)] = (info.st_mode, info.st_size, info.st_mtime_ns, body)
    return result


class RetirementCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.root = base / "instance"
        self.root.mkdir()
        store.initialize(self.root)
        catalog.initialize(self.root)
        self.tree = base / "legacy"
        self.inbox = self.tree / "INBOX/01-NEW"
        self.out = base / "out"
        self.put("INBOX/01-NEW/a/notes.md", b"# Notes\nalpha\n")
        self.put("INBOX/01-NEW/changed.md", b"# Changed\nbefore\n")
        self.put("INBOX/01-NEW/drop/bundle.zip", make_zip([("docs/a.md", b"# A\n")]))
        cohort_archives.expand(self.root, self.inbox, apply=True)
        cohort.ingest(self.root, self.inbox, system="legacy-new", actor="runner")
        # Everything below is added after intake: nothing here is in the ledger or the catalog.
        self.put("INBOX/01-NEW/changed.md", b"# Changed\nafter intake\n")
        self.put("INBOX/01-NEW/drop/other.zip", make_zip([("x.md", b"# X\n")]))
        self.put("INBOX/90-DUP/copy-of-notes.md", b"# Notes\nalpha\n")
        self.put("INBOX/01-NEW/video.mp4", b"\x00\x00\x00 ftypmp42 not text")
        self.put("INBOX/01-NEW/empty.md", b"")
        self.put("INBOX/01-NEW/a/notes.md:Zone.Identifier", b"[ZoneTransfer]\n")
        self.put("README.md", b"# legacy\n")
        self.put("tools/helper/run.py", b"print(1)\n")
        self.put(".git/HEAD", b"ref: refs/heads/main\n")
        os.symlink("README.md", self.tree / "link.md")
        self.mapping = ["INBOX/01-NEW=legacy-new"]

    def put(self, name, raw):
        path = self.tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)

    def build(self, rules=None, workers=2):
        args = ["manifest", "--root", str(self.root), "--tree", str(self.tree), "--out", str(self.out),
                "--workers", str(workers)]
        for item in self.mapping:
            args += ["--system", item]
        if rules is not None:
            path = Path(self.temp.name) / "rules.json"
            path.write_text(json.dumps(rules))
            args += ["--dispositions", str(path)]
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            status = retirement.main(args)
        summary = json.loads(stdout.getvalue())
        manifest = {}
        for line in Path(summary["manifest"]).read_text().splitlines()[1:]:
            entry = json.loads(line)
            manifest[entry["path"]] = entry
        return status, summary, manifest


class ManifestTests(RetirementCase):
    def test_every_file_gets_size_hash_and_one_explicit_category(self):
        status, summary, manifest = self.build()
        categories = {path: entry["category"] for path, entry in manifest.items()}
        self.assertEqual(categories, {
            "INBOX/01-NEW/a/notes.md": "receipt-verified",
            "INBOX/01-NEW/changed.md": "ledger-hash-mismatch",
            "INBOX/01-NEW/drop/bundle.zip": "archive-expanded",
            "INBOX/01-NEW/drop/other.zip": "archive-not-expanded",
            "INBOX/90-DUP/copy-of-notes.md": "receipt-by-content",
            "INBOX/01-NEW/video.mp4": "no-receipt",
            "INBOX/01-NEW/empty.md": "empty-file",
            "INBOX/01-NEW/a/notes.md:Zone.Identifier": "no-receipt",
            "README.md": "no-receipt",
            "tools/helper/run.py": "no-receipt",
            ".git/HEAD": "git-internal",
            "link.md": "symlink",
        })
        notes = manifest["INBOX/01-NEW/a/notes.md"]
        self.assertEqual((notes["size"], notes["sha256"]), (14, digest(b"# Notes\nalpha\n")))
        self.assertRegex(notes["receipt"], r"\AD\d+\Z")
        self.assertEqual(manifest["INBOX/90-DUP/copy-of-notes.md"]["receipt"], notes["receipt"])
        self.assertEqual(manifest["link.md"]["target"], "README.md")
        self.assertIsNone(manifest["link.md"]["sha256"])
        self.assertEqual(manifest["INBOX/01-NEW/drop/bundle.zip"]["archive"]["members"], 1)
        self.assertEqual(status, 1)
        self.assertEqual(summary["counts"]["files"], 12)
        self.assertEqual(summary["counts"]["bytes"], sum(e["size"] for e in manifest.values()))
        self.assertEqual(summary["categories"]["no-receipt"]["files"], 4)
        self.assertEqual(summary["unresolved"], 6)
        self.assertFalse(summary["ready"])

    def test_explicit_dispositions_resolve_gaps_but_never_override_a_receipt(self):
        rules = {"schema": "retirement-dispositions/1", "rules": [
            {"match": {"suffix": ".mp4"}, "disposition": "deferred-local-copy", "reason": "video, not reviewed"},
            {"match": {"suffix": ":Zone.Identifier"}, "disposition": "stream-sidecar", "reason": "sidecar"},
            {"match": {"prefix": "tools/"}, "disposition": "tooling", "reason": "legacy tooling"},
            {"match": {"path": "README.md"}, "disposition": "tooling", "reason": "readme"},
            {"match": {"sha256": digest(b"# Changed\nafter intake\n")}, "disposition": "superseded",
             "reason": "must not hide a changed registered file"},
            {"match": {"path": "INBOX/01-NEW/drop/other.zip"}, "disposition": "owner-waived", "reason": "waived"},
            {"match": {"prefix": "INBOX/"}, "disposition": "bogus", "reason": "must not win over a receipt"},
        ]}
        status, summary, manifest = self.build(rules)
        self.assertEqual(manifest["INBOX/01-NEW/video.mp4"]["category"], "disposition:deferred-local-copy")
        self.assertEqual(manifest["INBOX/01-NEW/video.mp4"]["reason"], "video, not reviewed")
        self.assertEqual(manifest["tools/helper/run.py"]["category"], "disposition:tooling")
        self.assertEqual(manifest["INBOX/01-NEW/changed.md"]["category"], "ledger-hash-mismatch")
        self.assertEqual(manifest["INBOX/01-NEW/drop/other.zip"]["category"], "disposition:owner-waived")
        self.assertEqual(manifest["INBOX/01-NEW/a/notes.md"]["category"], "receipt-verified")
        self.assertEqual(manifest["INBOX/01-NEW/drop/bundle.zip"]["category"], "archive-expanded")
        self.assertEqual((summary["unresolved"], summary["ready"], status), (1, False, 1))
        self.put("INBOX/01-NEW/changed.md", b"# Changed\nbefore\n")  # back to the ingested bytes
        self.out = Path(self.temp.name) / "out2"
        status, summary, manifest = self.build(rules)
        self.assertEqual(manifest["INBOX/01-NEW/changed.md"]["category"], "receipt-verified")
        self.assertEqual((summary["unresolved"], summary["ready"], status), (0, True, 0))

    def test_bad_rule_files_are_refused(self):
        for rules in ({"schema": "x", "rules": []},
                      {"schema": "retirement-dispositions/1", "rules": [{"match": {}, "disposition": "d", "reason": "r"}]},
                      {"schema": "retirement-dispositions/1",
                       "rules": [{"match": {"prefix": "a", "suffix": "b"}, "disposition": "d", "reason": "r"}]},
                      {"schema": "retirement-dispositions/1",
                       "rules": [{"match": {"path": "a"}, "disposition": "d"}]}):
            with self.subTest(rules=rules), self.assertRaises(retirement.RetirementError):
                self.build(rules)

    def test_run_is_read_only_and_output_is_private(self):
        before = snapshot(self.tree, self.root)
        self.build()
        self.assertEqual(snapshot(self.tree, self.root), before)
        self.assertEqual(self.out.stat().st_mode & 0o777, 0o700)
        for path in self.out.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600, path.name)

    def test_unreadable_and_changing_files_are_flagged_not_skipped(self):
        locked = self.tree / "locked.bin"
        locked.write_bytes(b"x")
        locked.chmod(0)
        if os.access(locked, os.R_OK):
            self.skipTest("running with permission override")
        self.addCleanup(locked.chmod, 0o600)
        _, summary, manifest = self.build()
        self.assertEqual(manifest["locked.bin"]["category"], "unreadable")
        self.assertIsNone(manifest["locked.bin"]["sha256"])
        self.assertEqual(summary["categories"]["unreadable"]["files"], 1)
        self.assertFalse(summary["ready"])

    def test_output_inside_the_tree_or_over_an_existing_run_is_refused(self):
        self.out = self.tree / "out"
        with self.assertRaises(retirement.RetirementError) as caught:
            self.build()
        self.assertEqual(str(caught.exception), "output_inside_tree")
        self.assertFalse(self.out.exists())

    def test_output_inside_the_instance_is_refused_without_changing_it(self):
        for out in (self.root, self.root / "retirement-output"):
            before = (self.root.stat().st_mode, sorted(p.name for p in self.root.iterdir()))
            self.out = out
            with self.assertRaises(retirement.RetirementError) as caught:
                self.build()
            self.assertEqual(str(caught.exception), "output_inside_instance")
            self.assertEqual((self.root.stat().st_mode, sorted(p.name for p in self.root.iterdir())), before)

    def test_an_unlistable_directory_is_unresolved_not_skipped(self):
        hidden = self.tree / "hidden"
        hidden.mkdir()
        (hidden / "inside.txt").write_bytes(b"x")
        hidden.chmod(0)
        if os.access(hidden, os.R_OK):
            self.skipTest("running with permission override")
        self.addCleanup(hidden.chmod, 0o700)
        _, summary, manifest = self.build()
        self.assertEqual((manifest["hidden"]["category"], manifest["hidden"]["kind"]), ("unreadable", "directory"))
        self.assertFalse(summary["ready"])
        self.out = Path(self.temp.name) / "out2"
        copy = Path(self.temp.name) / "restored"
        copy.mkdir()
        (copy / "hidden").mkdir()
        (copy / "hidden").chmod(0)
        self.addCleanup((copy / "hidden").chmod, 0o700)
        report = retirement.verify(summary["manifest"], copy)
        self.assertGreaterEqual(report["unreadable"], 1)
        self.assertGreater(report["mismatches"], 0)

    def test_missing_stores_are_refused_rather_than_reported_as_all_unregistered(self):
        (self.root / policy.storage_roots(self.root)["catalog_home"] / "catalog.sqlite3").unlink()
        with self.assertRaises(retirement.RetirementError) as caught:
            self.build()
        self.assertEqual(str(caught.exception), "catalog_unavailable")


class VerifyTests(RetirementCase):
    def verify(self, copy):
        if not hasattr(self, "summary"):
            self.summary = self.build()[1]
        summary = self.summary
        (Path(self.temp.name) / "verify.json").unlink(missing_ok=True)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            status = retirement.main(["verify", "--manifest", summary["manifest"], "--tree", str(copy),
                                      "--report", str(Path(self.temp.name) / "verify.json")])
        return status, json.loads(stdout.getvalue())

    def copy(self):
        import shutil
        copy = Path(self.temp.name) / "restored"
        shutil.copytree(self.tree, copy, symlinks=True)
        return copy

    def test_an_exact_copy_verifies_and_every_difference_is_counted(self):
        copy = self.copy()
        status, report = self.verify(copy)
        self.assertEqual(status, 0)
        self.assertEqual(report["mismatches"], 0)
        self.assertEqual(report["entries"], report["matched"])
        (copy / "README.md").write_bytes(b"# tampered\n")
        (copy / "tools/helper/run.py").write_bytes(b"print(2)\n")
        (copy / "INBOX/01-NEW/video.mp4").unlink()
        (copy / "extra.txt").write_bytes(b"new")
        (copy / "link.md").unlink()
        os.symlink("elsewhere", copy / "link.md")
        status, report = self.verify(copy)
        self.assertEqual(status, 1)
        self.assertEqual({k: report[k] for k in ("hash_mismatch", "size_mismatch", "missing", "extra", "link_mismatch")},
                         {"hash_mismatch": 1, "size_mismatch": 1, "missing": 1, "extra": 1, "link_mismatch": 1})
        detail = json.loads((Path(self.temp.name) / "verify.json").read_text())
        self.assertIn("INBOX/01-NEW/video.mp4", detail["missing"])
        self.assertEqual((Path(self.temp.name) / "verify.json").stat().st_mode & 0o777, 0o600)

    def test_recorded_deletions_are_accepted_only_for_that_path_and_hash(self):
        copy = self.copy()
        archive = copy / "INBOX/01-NEW/drop/other.zip"
        raw = archive.read_bytes()
        archive.unlink()
        log = Path(self.temp.name) / "deletions.jsonl"

        def record(relative, sha256):
            log.write_text(json.dumps({"inbox": str(copy / "INBOX/01-NEW"), "relative": relative,
                                       "sha256": sha256}) + "\n")
        _, summary, _ = self.build()
        run = lambda: retirement.verify(summary["manifest"], copy, deletions=log)  # noqa: E731
        record("drop/other.zip", digest(raw))
        report = run()
        self.assertEqual((report["removed"], report["missing"], report["mismatches"]), (1, 0, 0))
        record("drop/other.zip", digest(b"another file"))
        self.assertEqual((run()["removed"], run()["missing"]), (0, 1))
        record("drop/bundle.zip", digest(raw))
        self.assertEqual(run()["missing"], 1)
        (copy / "README.md").unlink()
        record("drop/other.zip", digest(raw))
        report = run()
        self.assertEqual((report["removed"], report["missing"], report["mismatches"]), (1, 1, 1))
        self.assertEqual(retirement.verify(summary["manifest"], copy)["missing"], 2)
        log.write_text("not json\n")
        with self.assertRaises(retirement.RetirementError):
            run()

    def test_a_tampered_manifest_is_refused(self):
        _, summary, _ = self.build()
        path = Path(summary["manifest"])
        path.write_text(path.read_text().replace('"size": 14', '"size": 15'))
        with self.assertRaises(retirement.RetirementError):
            retirement.main(["verify", "--manifest", str(path), "--tree", str(self.tree)])


class AccountTests(RetirementCase):
    """``account`` proves a restored instance still accounts for a baseline manifest (Kata r49h)."""

    def account(self, baseline, restored):
        (Path(self.temp.name) / "account.json").unlink(missing_ok=True)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            status = retirement.main(["account", "--baseline", baseline, "--restored", restored,
                                      "--report", str(Path(self.temp.name) / "account.json")])
        return status, json.loads(stdout.getvalue())

    def restored_instance(self, populated):
        root = Path(self.temp.name) / ("restored-instance" if populated else "empty-instance")
        root.mkdir()
        store.initialize(root)
        catalog.initialize(root)
        return root

    def test_the_same_catalog_accounts_for_every_entry(self):
        _, baseline, _ = self.build()
        self.out = Path(self.temp.name) / "out2"
        _, again, _ = self.build()
        status, report = self.account(baseline["manifest"], again["manifest"])
        self.assertEqual(status, 0)
        self.assertEqual((report["entries"], report["accounted"], report["mismatches"]), (12, 12, 0))
        self.assertEqual(report["baseline_categories"], report["restored_categories"])

    def test_a_restore_that_lost_receipts_is_counted_and_fails(self):
        _, baseline, _ = self.build()
        empty = self.restored_instance(False)
        self.root, self.out = empty, Path(self.temp.name) / "out2"
        _, lost, _ = self.build()
        status, report = self.account(baseline["manifest"], lost["manifest"])
        self.assertEqual(status, 1)
        self.assertGreaterEqual(report["lost"], 2)  # the verified note and the by-content copy
        self.assertEqual(report["mismatches"], report["lost"] + report["changed"] + report["missing"])
        detail = json.loads((Path(self.temp.name) / "account.json").read_text())
        self.assertIn("INBOX/01-NEW/a/notes.md", detail["lost"])
        self.assertEqual((Path(self.temp.name) / "account.json").stat().st_mode & 0o777, 0o600)

    def test_gaps_closed_since_the_baseline_are_not_a_mismatch(self):
        _, baseline, _ = self.build()
        self.out = Path(self.temp.name) / "out2"
        rules = {"schema": "retirement-dispositions/1", "rules": [
            {"match": {"prefix": "tools/"}, "disposition": "tooling", "reason": "legacy tooling"}]}
        _, later, _ = self.build(rules)
        status, report = self.account(baseline["manifest"], later["manifest"])
        self.assertEqual((status, report["mismatches"], report["improved"]), (0, 0, 1))

    def manifest_of(self, name, entries):
        body = "".join(json.dumps(e, sort_keys=True) + "\n" for e in entries)
        header = {"schema": retirement.MANIFEST_SCHEMA, "entries": len(entries),
                  "entries_sha256": digest(body.encode()), "catalog_revision": 1}
        path = Path(self.temp.name) / name
        path.write_text(json.dumps(header) + "\n" + body)
        return str(path)

    def test_a_different_receipt_for_the_same_bytes_is_lost_not_accounted(self):
        sha = digest(b"same bytes")
        entry = {"path": "a.md", "size": 10, "sha256": sha, "category": "receipt-by-content", "receipt": "D1"}
        baseline = self.manifest_of("baseline.jsonl", [entry, {**entry, "path": "b.md", "category": "receipt-verified"}])
        kept = self.manifest_of("kept.jsonl", [entry, {**entry, "path": "b.md", "category": "receipt-verified"}])
        self.assertEqual(self.account(baseline, kept)[1]["mismatches"], 0)
        other = {"receipt": "D2"}
        for name, category in (("by-content", "receipt-by-content"), ("verified", "receipt-verified")):
            restored = self.manifest_of(name + ".jsonl", [
                {**entry, **other, "category": category},
                {**entry, **other, "path": "b.md", "category": "receipt-by-content"}])
            status, report = self.account(baseline, restored)
            self.assertEqual((status, report["lost"]), (1, 2), name)

    def test_changed_bytes_and_missing_entries_are_mismatches(self):
        _, baseline, _ = self.build()
        self.put("README.md", b"# changed since the baseline\n")
        (self.tree / "tools/helper/run.py").unlink()
        self.out = Path(self.temp.name) / "out2"
        _, later, _ = self.build()
        status, report = self.account(baseline["manifest"], later["manifest"])
        self.assertEqual((status, report["changed"], report["missing"]), (1, 1, 1))


if __name__ == "__main__":
    unittest.main()
