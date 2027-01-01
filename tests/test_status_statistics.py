"""``status`` is a cheap readiness check; exact reporting counts are opt-in (Kata x9yz). All data is synthetic."""
from contextlib import closing
import hashlib
import json
import unittest
from unittest import mock

from tests.test_published_snapshot import SnapshotCase
from tools.context_index import context_index as index, snapshot

EXPENSIVE = ("from sections", "json_each")


class StatementLog:
    """Every SQL statement the index CLI runs on its read-only connection."""

    def __init__(self):
        self.statements = []
        real = index.readonly

        def traced(path):
            connection = real(path)
            connection.set_trace_callback(self.statements.append)
            return connection
        self.patch = mock.patch("tools.context_index.cli.readonly", traced)

    def __enter__(self):
        self.patch.start()
        return self

    def __exit__(self, *exc):
        self.patch.stop()

    def expensive(self):
        return [text for text in self.statements if any(mark in text.lower() for mark in EXPENSIVE)]


class Readiness(SnapshotCase):
    def digest(self):
        return hashlib.sha256(self.db.read_bytes()).hexdigest()

    def test_default_status_reads_no_section_and_says_what_it_left_out(self):
        with StatementLog() as log:
            code, out, err = self.cli("status")
        status = json.loads(out)
        self.assertEqual((code, err, status["fresh"], status["documents"]), (0, "", True, 2))
        self.assertEqual(log.expensive(), [])
        self.assertNotIn("sections", status)
        self.assertNotIn("low_reasons", status["confidence"])
        self.assertEqual((status["confidence"]["normal"], status["confidence"]["low"]), (2, 0))
        self.assertFalse(status["statistics"]["included"])
        self.assertIn("--statistics", status["statistics"]["request"])

    def test_status_refuses_a_leftover_docbank_backend_choice_and_accepts_local(self):
        (self.root / "config").mkdir(exist_ok=True)
        choice = self.root / "config/substrate.local.json"
        choice.write_text('{"backend": "docbank"}')
        code, out, err = self.cli("status")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("no longer supported", err)
        choice.write_text('{"backend": "local"}')
        self.assertEqual(self.cli("status")[0], 0)

    def test_pending_and_document_stale_state_is_reported_without_the_scan(self):
        self.select("documents/c.md", "# Gamma\n\ngammaword is here.\n")
        (self.root / "documents/a.md").write_text("# Alpha\n\nEdited.\n")
        with StatementLog() as log:
            status = json.loads(self.cli("status")[1])
        self.assertEqual(log.expensive(), [])
        self.assertTrue(status["fresh"])
        self.assertEqual((status["pending_documents"], status["stale_documents"]), (1, 1))

    def test_a_whole_index_refusal_is_reported_stale_without_the_scan(self):
        (self.root / "config/policy.local.json").write_text(json.dumps({"excluded_name_patterns": ["zzz"]}))
        with StatementLog() as log:
            code, out, _ = self.cli("status")
        report = json.loads(out)
        self.assertEqual((code, report["fresh"]), (1, False))
        self.assertIn("policy_hash", " ".join(report["reasons"]))
        self.assertEqual((log.expensive(), "sections" in report), ([], False))

    def test_neither_status_form_writes_the_index(self):
        before = self.digest()
        self.cli("status")
        self.cli("status", "--statistics")
        self.assertEqual(self.digest(), before)


class Statistics(SnapshotCase):
    def test_statistics_are_exact_and_come_from_the_published_snapshot(self):
        status = json.loads(self.cli("status", "--statistics")[1])
        with closing(index.readonly(self.db)) as connection:
            sections = connection.execute("SELECT count(*) FROM sections").fetchone()[0]
            published = snapshot.published_at(connection)
        self.assertGreater(sections, 2)
        self.assertEqual((status["documents"], status["sections"]), (2, sections))
        self.assertEqual(status["confidence"], {"contract": "confidence-v1", "normal": 2, "low": 0, "low_reasons": {}})
        self.assertEqual(status["statistics"], {"included": True, "basis": "published snapshot",
                                                "index_published_at": published})

    def test_statistics_do_not_count_pending_documents(self):
        self.select("documents/c.md", "# Gamma\n\ngammaword is here.\n")
        status = json.loads(self.cli("status", "--statistics")[1])
        self.assertEqual((status["documents"], status["pending_documents"]), (2, 1))

    def test_an_empty_index_reports_zero_counts(self):
        self.config["documents"] = []
        self.build()
        status = json.loads(self.cli("status", "--statistics")[1])
        self.assertEqual((status["documents"], status["sections"]), (0, 0))
        self.assertEqual(status["confidence"], {"contract": "confidence-v1", "normal": 0, "low": 0, "low_reasons": {}})

    def test_a_publication_during_the_read_is_refused_not_mixed(self):
        real = snapshot.Reader.recheck

        def publish_meanwhile(reader):
            self.select("documents/c.md", "# Gamma\n\ngammaword is here.\n")
            self.build()
            return real(reader)
        with mock.patch.object(snapshot.Reader, "recheck", publish_meanwhile):
            code, out, err = self.cli("status", "--statistics")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("became stale during read", err)


if __name__ == "__main__":
    unittest.main()
