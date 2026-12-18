"""The ``local`` Retriever backend passes the shared contract, and search/get reach it (Kata qmpw)."""
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import sqlite3
from unittest import mock
import unittest

from tests.substrate_contract import RetrieverContract
from tests.support import WorkspaceCase
from tools.context_index import cli, context_index as index
from tools.review_events import corrections
from tools.review_events import event_store as events
from tools.substrate import registry
from tools.substrate.errors import RetrieverFailure
from tools.substrate.local_retriever import LocalRetriever
from tools.substrate.ports import Retriever

DOCUMENTS = {
    "orbit.md": "# Orbital Mechanics\n\nKepler ellipse periapsis. Rotation schedule notes.\n\n"
                "## Transfer Windows\n\nHohmann transfer burn timing.\n",
    "garden.md": "# Garden Planning\n\nTomato trellis. Rotation rotation compost.\n\n"
                 "## Irrigation\n\nDrip emitter spacing. Rotation schedule. Backups pump.\n",
    "kitchen.md": "# Kitchen Inventory\n\nSaffron cardamom pantry rotation.\n",
    "policy.md": "# Retention Policy\n\nBackups backups backups are kept for 30 days.\n\n"
                 "## Exceptions\n\nLegal holds suspend deletion.\n",
}
CLAIM = "Backups backups backups are kept for 30 days"
RECEIPT = "data/extractions/.local/D9/" + "a" * 64 + "/extraction.json"


class Fixture(WorkspaceCase):
    """A synthetic selection with one open claim correction and one superseded receipt."""

    def setUp(self):
        super().setUp()
        (self.root / "documents").mkdir()
        for name, text in DOCUMENTS.items():
            (self.root / "documents" / name).write_text(text)
        self.config["documents"] = [{"path": f"documents/{name}", "role": "toolkit-documentation",
                                     "context": []} for name in DOCUMENTS]
        self.registration()
        events.initialize(self.root)
        corrections.initialize(self.root)
        self.build()
        corrections.append(self.root, [{
            "kind": "dispute", "locator": "documents/policy.md#retention-policy", "claim": CLAIM,
            "summary": "Disputed.", "source": {"type": "question", "question": "How long?",
                                               "answer": "Ninety days.", "answered_by": "records-officer",
                                               "answered_on": "2024-05-01"}}],
            "test-runner", "req-1", corrections.status(self.root)["state_token"])
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("INSERT INTO superseded_receipts VALUES ('D9','D10','documents/orbit.md','2024-05-01')")
            db.commit()
        self.connection = index.readonly(self.db)
        self.addCleanup(self.connection.close)
        self.selection = index.load_manifest(self.manifest, self.root)[0]

    def runTest(self):
        pass


class LocalRetrieverContract(RetrieverContract, unittest.TestCase):
    def make_backend(self):
        self.fixture = Fixture()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        return registry.retriever("local", connection=self.fixture.connection, root=self.fixture.root,
                                  config=self.fixture.selection)

    def score_direction(self, lane):
        return "lower"  # FTS5 bm25

    def scenario(self):
        return {
            "common_query": "rotation", "path": "documents/garden.md",
            "low_query": "backups", "low_path": "documents/policy.md",
            "absent_query": "zzqqxx wwvvuu", "partial_query": "saffron zzqqxx",
            "uncombined_query": "saffron kepler",
            "locator": "documents/orbit.md#orbital-mechanics", "other_locator": "documents/garden.md#irrigation",
            "superseded": (RECEIPT + "#orbital-mechanics", "documents/orbit.md"),
            "missing_locator": "documents/orbit.md#no-such-section",
            "claim": ("documents/policy.md#renamed-section", "Legal holds suspend deletion",
                      "documents/policy.md#retention-policy/exceptions"),
        }


class LocalRetrieverSpecifics(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.retriever = LocalRetriever(self.fixture.connection, root=self.fixture.root,
                                        config=self.fixture.selection)

    def test_it_satisfies_the_retriever_port_and_has_one_lexical_lane(self):
        self.assertIsInstance(self.retriever, Retriever)
        self.assertEqual((self.retriever.name, self.retriever.lanes), ("local", frozenset({"lexical"})))

    def test_an_unknown_backend_name_is_refused(self):
        with self.assertRaises(ValueError):
            registry.retriever("nonexistent")

    def test_get_without_a_selection_config_is_a_coded_failure(self):
        with self.assertRaises(RetrieverFailure) as raised:
            LocalRetriever(self.fixture.connection, root=self.fixture.root).get("documents/orbit.md")
        self.assertEqual(raised.exception.code, "no-config")

    def test_a_refusal_keeps_the_index_message_and_cause(self):
        with self.assertRaises(RetrieverFailure) as raised:
            self.retriever.search("rotation", limit=0)
        self.assertEqual(str(raised.exception), "--limit must be between 1 and 50")
        self.assertIsInstance(raised.exception.__cause__, index.IndexError_)

    def test_the_search_envelope_is_unchanged_for_the_legacy_entry_point(self):
        result = index.search(self.fixture.connection, "zzqqxx", 5, None, root=self.fixture.root)
        self.assertEqual(result["hits"], [])
        self.assertEqual(result["absence"]["classification"], "absent-corpus")
        self.assertNotIn("lane", result["absence"])

    def test_exclusion_counts_passages_and_the_legacy_search_raises_index_errors(self):
        result = index.search(self.fixture.connection, "backups", 5, None, root=self.fixture.root,
                              low_confidence="exclude")
        self.assertGreaterEqual(result["low_confidence_excluded"], 1)
        with self.assertRaises(index.IndexError_):
            index.search(self.fixture.connection, "backups", 5, None, root=self.fixture.root,
                         low_confidence="hide")


class CommandLineUsesThePort(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        fixture = self.fixture
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--root", str(fixture.root), "--manifest", str(fixture.manifest),
                             "--db", str(fixture.db), *argv])
        return code, out.getvalue(), err.getvalue()

    def test_search_get_and_get_many_run_through_the_local_retriever(self):
        for method, argv in (("search", ("search", "rotation")), ("get", ("get", "documents/orbit.md#orbital-mechanics")),
                             ("get_many", ("get-many", "documents/orbit.md#orbital-mechanics"))):
            with self.subTest(method=method), mock.patch.object(
                    LocalRetriever, method, autospec=True, side_effect=getattr(LocalRetriever, method)) as spy:
                code, out, err = self.run_cli(*argv)
            self.assertEqual(code, 0, err)
            spy.assert_called_once()
            json.loads(out)

    def test_the_retriever_is_built_through_the_registry_and_only_for_the_commands_that_use_it(self):
        # find-conflicts calls ``index.search``, which resolves its own backend through the registry.
        for argv, built in ((("status",), 0), (("search", "rotation"), 1), (("find-conflicts", "rotation"), 1),
                            (("get", "documents/orbit.md#orbital-mechanics"), 1)):
            with self.subTest(argv=argv), mock.patch.object(
                    registry, "retriever", side_effect=registry.retriever) as built_by:
                code, _, err = self.run_cli(*argv)
            self.assertEqual(code, 0, err)
            self.assertEqual(built_by.call_count, built)

    def test_search_without_a_retriever_resolves_the_backend_through_the_registry(self):
        with mock.patch.object(registry, "retriever", side_effect=registry.retriever) as built_by:
            index.search(self.fixture.connection, "rotation", 3, None, root=self.fixture.root)
        built_by.assert_called_once()
        self.assertEqual(built_by.call_args.args, ("local",))

    def test_a_refused_get_prints_the_index_message_and_exits_one(self):
        code, out, err = self.run_cli("get", "documents/missing.md#nothing")
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err.startswith("context-index: "))

    def test_stale_and_superseded_reads_keep_their_typed_status(self):
        code, out, _ = self.run_cli("get", "documents/orbit.md#orbital-mechanics",
                                    "--expected-source-hash=" + "0" * 64)
        self.assertEqual((code, json.loads(out)["status"]), (0, "stale"))
        code, out, _ = self.run_cli("get", RECEIPT + "#orbital-mechanics")
        self.assertEqual((code, json.loads(out)["status"]), (0, "superseded"))


if __name__ == "__main__":
    unittest.main()
