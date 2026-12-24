"""An in-place publication equals a clean build of the same inputs and fails closed (Kata e284).

Synthetic fixtures in temporary workspaces (``tools/diagnostics/publish_benchmark.py``); the audience is
operators and trusted teammates, so these check outcomes: what a reader would see, what is written, and
that a changed or unreadable input never publishes.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from tools.context_index import context_index as index, proof_cache, renditions
from tools.diagnostics import publish_benchmark as bench

COUNT = 10

# A publisher that dies mid-transaction: it spills dirty pages (and so the rollback journal) to disk, tells
# the parent, and waits to be killed. SIGKILL runs no cleanup, so the journal stays hot.
KILLED_PUBLISHER = """
import sys, time
from pathlib import Path
from unittest import mock
from tools.context_index import context_index as index, proof_cache, renditions
root, manifest = Path(sys.argv[1]), Path(sys.argv[2])
db = root / "tools/context_index/.local/index.sqlite3"
real, calls = renditions.store_document, []
def stall(connection, entry, engine):
    real(connection, entry, engine)
    calls.append(1)
    if len(calls) == 2:
        connection.execute("PRAGMA cache_size=1")
        for n in range(3000):
            connection.execute("INSERT INTO metadata VALUES (?,?)", (f"pad-{n}", "x" * 200))
        print("ready", flush=True)
        time.sleep(600)
config, checksum = index.load_manifest(manifest, root)
with mock.patch.object(proof_cache, "_now_ns", lambda: time.time_ns() + 3 * 10 ** 9), \
        mock.patch.object(renditions, "store_document", stall), index.publication_lock(db):
    index.build(root, manifest, db, config, checksum)
"""


def aged():
    return mock.patch.object(proof_cache, "_now_ns", lambda: time.time_ns() + 3 * 10 ** 9)


def snapshot(db):
    """Everything a reader can observe of the index, independent of row ids and the publication time."""
    with closing(index.readonly(db)) as c:
        rows = lambda sql: [tuple(r) for r in c.execute(sql)]
        return {
            "documents": rows("SELECT * FROM documents ORDER BY path"),
            "sections": rows("SELECT path,locator,title,kind,line_start,line_end,lead_end,text,lead_text,table_header "
                             "FROM sections ORDER BY locator"),
            "parents": rows("SELECT s.locator,p.locator FROM sections s LEFT JOIN sections p ON p.id=s.parent_id ORDER BY 1"),
            "aliases": rows("SELECT a.locator,s.locator FROM aliases a JOIN sections s ON s.id=a.section_id ORDER BY 1"),
            "fts": rows("SELECT s.locator,f.title,f.text FROM search_fts f JOIN sections s ON s.id=f.rowid ORDER BY 1"),
            "locations": rows("SELECT * FROM rendition_locations ORDER BY locator"),
            "renditions": rows("SELECT * FROM rendition_documents ORDER BY path"),
            "confidence": rows("SELECT * FROM document_confidence ORDER BY path"),
            "pins": rows("SELECT * FROM document_pins ORDER BY path"),
            "superseded": rows("SELECT * FROM superseded_receipts ORDER BY receipt_id"),
            "selection": rows("SELECT config FROM published_selection"),
            "metadata": rows("SELECT * FROM metadata WHERE key!='published_at' ORDER BY key"),
            "search": [[tuple(r) for r in c.execute(
                "SELECT s.locator,bm25(search_fts) FROM search_fts JOIN sections s ON s.id=search_fts.rowid "
                "WHERE search_fts MATCH ? ORDER BY bm25(search_fts),s.locator", (word,))]
                for word in ("Synthetic", "Second", "Note", "absentword")],
        }


class IncrementalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "instance"
        self.root.mkdir()
        bench.build(self.root, COUNT)
        self.manifest = self.root / bench.MANIFEST
        self.full = json.loads(self.manifest.read_text())
        self.db = self.root / "tools/context_index/.local/index.sqlite3"

    def select(self, numbers):
        value = dict(self.full, renditions=[self.full["renditions"][n - 1] for n in numbers])
        self.manifest.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")

    def publish(self, db=None, **environment):
        db = db or self.db
        config, checksum = index.load_manifest(self.manifest, self.root)
        with aged(), mock.patch.dict(os.environ, environment), index.publication_lock(db):
            return index.build(self.root, self.manifest, db, config, checksum)["publication"]

    def clean_copy(self):
        """The index a clean build of the current manifest produces (same instance, another path)."""
        other = self.root / "tools/context_index/.local/clean.sqlite3"
        other.unlink(missing_ok=True)
        self.publish(other, **{index.FULL_BUILD: "1"})
        return snapshot(other)

    def test_adding_changing_and_removing_selections_equals_a_clean_build(self):
        self.select(range(1, 9))
        self.assertEqual(self.publish()["mode"], "clean")
        self.assertEqual(self.publish()["mode"], "unchanged")
        self.select([*range(1, 9), 9, 10])  # added
        report = self.publish()
        self.assertEqual((report["mode"], report["documents_written"], report["documents_unchanged"]),
                         ("incremental", 2, 8))
        self.assertEqual(snapshot(self.db), self.clean_copy())
        self.select([1, 2, 3, 5, 6, 7, 8, 9, 10])  # removed
        report = self.publish()
        self.assertEqual((report["mode"], report["documents_removed"], report["documents_unchanged"]), ("incremental", 1, 9))
        self.assertEqual(snapshot(self.db), self.clean_copy())
        self.select([10, 9, 8, 7, 6, 5, 4])  # removed and re-added, reordered
        self.assertEqual(self.publish()["mode"], "incremental")
        self.assertEqual(snapshot(self.db), self.clean_copy())

    def test_an_unchanged_selection_writes_nothing(self):
        self.select(range(1, 6))
        self.publish()
        before = (self.db.read_bytes(), os.stat(self.db).st_mtime_ns)
        report = self.publish()
        self.assertEqual((report["mode"], report["documents_written"]), ("unchanged", 0))
        self.assertEqual((self.db.read_bytes(), os.stat(self.db).st_mtime_ns), before)

    def test_a_delta_opens_only_the_changed_documents(self):
        self.select(range(1, 9))
        self.publish()
        self.select(range(1, 10))
        opened = []
        real = renditions._check_selection
        with mock.patch.object(renditions, "_check_selection", lambda work, item: (opened.append(item["path"]), real(work, item))[1]):
            self.assertEqual(self.publish()["mode"], "incremental")
        self.assertEqual(opened, [self.full["renditions"][8]["path"]])

    def test_a_retained_file_changed_after_publication_refuses_and_keeps_the_index(self):
        self.select(range(1, 6))
        self.publish()
        published = self.db.read_bytes()
        target = self.root / self.full["renditions"][0]["path"]
        before = target.stat()
        target.write_bytes(target.read_bytes()[:-2] + b"X\n")  # same size; mtime restored, ctime cannot be
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.select(range(1, 7))
        with self.assertRaises(index.IndexError_):
            self.publish()
        self.assertEqual(self.db.read_bytes(), published)
        self.assertFalse(list(self.db.parent.glob("*-journal")))

    def test_a_failed_check_before_the_commit_rolls_back_the_generation(self):
        self.select(range(1, 6))
        self.publish()
        published = snapshot(self.db)
        self.select(range(1, 8))
        config, checksum = index.load_manifest(self.manifest, self.root)

        def refuse():
            raise index.IndexError_("guard refused")
        with aged(), index.publication_lock(self.db), self.assertRaises(index.IndexError_):
            index.build(self.root, self.manifest, self.db, config, checksum, publication_guard=refuse)
        self.assertEqual(snapshot(self.db), published)
        self.select(range(1, 8))
        self.assertEqual(self.publish()["mode"], "incremental")

    def test_an_interrupted_update_leaves_the_last_generation_for_readers(self):
        self.select(range(1, 6))
        self.publish()
        published = snapshot(self.db)
        self.select(range(1, 9))
        real = renditions.store_document
        calls = []

        def crash(connection, entry, engine):
            real(connection, entry, engine)
            calls.append(1)
            if len(calls) == 2:
                connection.execute("PRAGMA cache_size=1")  # push dirty pages (and the journal) to disk
                for n in range(3000):
                    connection.execute("INSERT INTO metadata VALUES (?,?)", (f"pad-{n}", "x" * 200))
                raise KeyboardInterrupt  # process death: no cleanup beyond what the OS does
        with aged(), mock.patch.object(renditions, "store_document", crash), index.publication_lock(self.db), \
                self.assertRaises(KeyboardInterrupt):
            config, checksum = index.load_manifest(self.manifest, self.root)
            index.build(self.root, self.manifest, self.db, config, checksum)
        self.assertEqual(snapshot(self.db), published)

    def test_build_recovers_the_journal_a_killed_publisher_left(self):
        self.select(range(1, 6))
        self.publish()
        published = snapshot(self.db)
        self.select(range(1, 9))
        child = subprocess.Popen([sys.executable, "-c", KILLED_PUBLISHER, str(self.root), str(self.manifest)],
                                 stdout=subprocess.PIPE, text=True, cwd=Path(__file__).resolve().parents[1])
        self.addCleanup(child.stdout.close)
        try:
            self.assertEqual(child.stdout.readline().strip(), "ready")
        finally:
            child.send_signal(signal.SIGKILL)
            child.wait()
        journal = Path(str(self.db) + "-journal")
        self.assertTrue(journal.exists())
        report = self.publish()  # no reader runs in between: the build itself recovers the journal
        self.assertFalse(journal.exists())
        self.assertIn(report["mode"], ("incremental", "clean"))
        self.assertNotEqual(snapshot(self.db), published)
        self.assertEqual(snapshot(self.db), self.clean_copy())

    def test_a_reader_leaves_a_journal_alone_while_a_publisher_holds_the_lock(self):
        self.select(range(1, 6))
        self.publish()
        journal = Path(str(self.db) + "-journal")
        journal.write_bytes(b"\0" * 512)
        with index.publication_lock(self.db), mock.patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
            index.recover_journal(self.db)
        self.assertEqual(connect.call_count, 0)
        self.assertTrue(journal.exists())

    def test_a_clean_build_is_the_fallback_when_the_engine_or_index_changed(self):
        self.select(range(1, 5))
        self.publish()
        with mock.patch.object(index, "engine_fingerprint", lambda: "other-engine"):
            report = self.publish()
        self.assertEqual(report["mode"], "clean")
        self.assertIn("engine_fingerprint", report["fallback"])
        self.assertEqual(self.publish(**{index.FULL_BUILD: "1"})["fallback"], "clean build requested")
        self.db.unlink()
        self.assertEqual(self.publish()["fallback"], "no published index")

    def test_a_concurrent_reader_sees_one_generation(self):
        self.select(range(1, 6))
        self.publish()
        reader = index.readonly(self.db)
        self.addCleanup(reader.close)
        before = reader.execute("SELECT count(*) FROM documents").fetchone()[0]
        self.select(range(1, 9))
        with mock.patch.object(index, "LOCK_WAIT", 1):
            report = self.publish()  # cannot commit under the reader's snapshot: falls back, never mixes
        self.assertIn(report["mode"], ("incremental", "clean"))
        self.assertEqual(reader.execute("SELECT count(*) FROM documents").fetchone()[0], before)


if __name__ == "__main__":
    unittest.main()
