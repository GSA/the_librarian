"""The shared read-time overlay loader and the fresh-index helper that every reader opens an index through."""

from contextlib import closing
import sqlite3
from unittest.mock import patch

from tools.context_index import context_index as index
from tools.review_events import corrections, event_store as events

from tests.support import WorkspaceCase

POLICY = "# Retention policy\n\nBackups are kept for 30 days before deletion.\n"


class OverlayLoader(WorkspaceCase):
    def test_an_absent_store_reads_as_none(self):
        self.assertIsNone(index.read_overlay("corrections", "Claim-correction", self.root))

    def test_a_present_store_reads_as_its_snapshot(self):
        events.initialize(self.root)
        corrections.initialize(self.root)
        snapshot = index.read_overlay("corrections", "Claim-correction", self.root)
        self.assertEqual(snapshot.records, [])

    def test_a_damaged_store_refuses_with_the_overlay_label(self):
        events.initialize(self.root)
        corrections.initialize(self.root)
        _, db, _ = corrections.locations(self.root)
        with closing(sqlite3.connect(db)) as connection:
            connection.execute("DROP TRIGGER immutable_corrections_update")
            connection.commit()
        with self.assertRaisesRegex(index.IndexError_, "Claim-correction store failed validation; no result"):
            index.read_overlay("corrections", "Claim-correction", self.root)

    def test_a_missing_adapter_names_the_install_step(self):
        with patch("importlib.import_module", side_effect=ImportError("no mcp")), \
                self.assertRaisesRegex(index.IndexError_, "Agent-contradiction store unavailable; install"):
            index.overlay_store("contradictions", "Agent-contradiction")


class FreshIndex(WorkspaceCase):
    def setUp(self):
        super().setUp()
        (self.root / "documents").mkdir()
        (self.root / "documents/policy.md").write_text(POLICY)
        self.config["documents"] = [{"path": "documents/policy.md", "role": "policy", "context": []}]
        self.registration()
        self.build()
        self.loaded = index.load_manifest(self.manifest, self.root)

    def opened(self, **options):
        config, checksum = self.loaded
        return index.open_index(self.root, self.manifest, self.db, config, checksum, **options)

    def test_a_current_index_has_no_stale_reasons(self):
        with self.opened(reuse=True) as (connection, stale):
            self.assertEqual(stale(), [])
            self.assertEqual(connection.execute("SELECT count(*) FROM documents").fetchone()[0], 1)

    def test_a_changed_source_is_reported_on_every_check_after_it_changes(self):
        with self.opened(reuse=True) as (_, stale):
            self.assertEqual(stale(), [])
            (self.root / "documents/policy.md").write_text(POLICY + "Logs are reviewed weekly.\n")
            self.assertEqual(stale(), ["source changed: documents/policy.md"])

    def test_the_connection_is_closed_on_exit_and_on_error(self):
        with self.opened() as (connection, _):
            pass
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")
        with self.assertRaises(KeyError), self.opened() as (connection, _):
            raise KeyError
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")

    def test_a_missing_index_refuses_to_open(self):
        self.db.unlink()
        with self.assertRaisesRegex(index.IndexError_, "Index missing"), self.opened():
            pass

    def test_the_caller_supplied_expectation_is_used(self):
        config, checksum = self.loaded
        expected = {**index.metadata_expected(self.root, checksum, config), "manifest_hash": "0" * 64}
        with self.opened(expected=expected) as (_, stale):
            self.assertEqual(stale(), ["metadata changed: manifest_hash"])
