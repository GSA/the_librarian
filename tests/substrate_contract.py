"""Reusable contract tests for substrate ports (Kata abte).

A backend's test module mixes a contract class into ``unittest.TestCase`` and fills in the hooks::

    class LocalBackupContract(BackupContract, unittest.TestCase):
        def make_backend(self): ...
        def prepare_instance(self, root): ...
        def corrupt(self, output): ...

The contract classes are mixins, not test cases, so importing them here never runs them on their own.
Every case works in temporary workspaces that ``SubstrateContract`` creates and removes. No contract
reads source document text, and no case depends on a backend's file layout except through the hooks.
``RetrieverContract`` (Kata qmpw) takes a ``scenario`` hook describing a small synthetic corpus.
Sibling Katas add the contracts for the other ports next to these.
"""
from pathlib import Path
import tempfile

from tools.substrate.errors import BackupFailure, OUTPUT_EXISTS, OUTPUT_INSIDE_INSTANCE, RetrieverFailure


class SubstrateContract:
    """Temporary-workspace plumbing shared by every port contract."""

    def workspace(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name)

    def make_backend(self):
        raise NotImplementedError("a backend test supplies the port implementation")


class BackupContract(SubstrateContract):
    """Behavior every ``Backup`` backend must show. Hooks: ``prepare_instance`` and ``corrupt``."""

    def prepare_instance(self, root):
        """Initialize a small instance at ``root`` (an empty existing directory) with at least a catalog."""
        raise NotImplementedError

    def corrupt(self, output):
        """Damage the backup written at ``output`` so that ``verify`` must refuse it."""
        raise NotImplementedError

    def setUp(self):
        super().setUp()
        self.backend = self.make_backend()
        self.root = self.workspace() / "instance"
        self.root.mkdir()
        self.prepare_instance(self.root)
        self.output = self.workspace() / "backup"

    def test_a_created_backup_verifies_and_reports_its_stores(self):
        manifest = self.backend.create(self.root, self.output)
        names = {store["name"] for store in manifest["stores"]}
        self.assertIn("catalog", names)
        result = self.backend.verify(self.output)
        self.assertIs(result["ok"], True)
        self.assertEqual({store["name"] for store in result["stores"]}, names)
        self.assertIsInstance(result["searchable_restore_ready"], bool)
        self.assertIsInstance(result["archive_deletion_safe"], bool)

    def test_inspect_reports_the_created_stores_without_claiming_verification(self):
        manifest = self.backend.create(self.root, self.output)
        report = self.backend.inspect(self.output)
        self.assertIs(report["verified"], False)
        self.assertEqual(report["stores"], manifest["stores"])

    def test_verify_refuses_a_damaged_backup_with_a_coded_failure(self):
        self.backend.create(self.root, self.output)
        self.corrupt(self.output)
        with self.assertRaises(BackupFailure) as raised:
            self.backend.verify(self.output)
        self.assertTrue(raised.exception.code)

    def test_create_never_replaces_an_existing_backup(self):
        self.backend.create(self.root, self.output)
        with self.assertRaises(BackupFailure) as raised:
            self.backend.create(self.root, self.output)
        self.assertEqual(raised.exception.code, OUTPUT_EXISTS)
        self.assertIs(self.backend.verify(self.output)["ok"], True)

    def test_create_refuses_an_output_inside_the_instance(self):
        with self.assertRaises(BackupFailure) as raised:
            self.backend.create(self.root, self.root / "inside")
        self.assertEqual(raised.exception.code, OUTPUT_INSIDE_INSTANCE)

    def test_inventory_lists_every_initialized_store_with_its_snapshots(self):
        inventory = self.backend.inventory(self.root)
        self.assertIn("catalog", inventory)
        for report in inventory.values():
            self.assertGreaterEqual(report["snapshots"], 1)
            self.assertIn("total_bytes", report)

    def test_prune_changes_nothing_unless_applied(self):
        before = self.backend.inventory(self.root)
        report = self.backend.prune(self.root)
        self.assertIn("catalog", report)
        self.assertTrue(all(entry["applied"] is False for entry in report.values()))
        self.assertEqual(self.backend.inventory(self.root), before)

    def test_prune_of_one_store_reports_only_that_store(self):
        self.assertEqual(set(self.backend.prune(self.root, store="catalog")), {"catalog"})


class RetrieverContract(SubstrateContract):
    """Behavior every ``Retriever`` backend must show.

    Hook ``scenario()`` returns a mapping over a corpus the backend serves:

    - ``common_query``: matches at least three sections in at least two documents;
    - ``low_query``: its best-ranked section is low confidence and some other matching section is normal;
    - ``absent_query``: no term appears; ``partial_query``: only some terms appear;
    - ``uncombined_query``: every term appears but never together;
    - ``low_path``: a selected document whose only ``low_query`` matches are low confidence;
    - ``path``: a selected document that ``common_query`` matches;
    - ``locator`` and ``other_locator``: locators in different documents that ``get`` serves;
    - ``superseded``: ``(requested_locator, replacement_document)`` for a receipt a selected one replaced.
    """

    def scenario(self):
        raise NotImplementedError

    def setUp(self):
        super().setUp()
        self.backend = self.make_backend()
        self.case = self.scenario()

    def test_the_backend_names_its_lanes_and_every_hit_reports_the_lane_and_mode_used(self):
        self.assertTrue(self.backend.lanes)
        found = self.backend.search(self.case["common_query"], limit=10)
        self.assertTrue(found.hits)
        self.assertIn(found.lane, self.backend.lanes)
        self.assertEqual(found.mode, "include")
        for hit in found.hits:
            self.assertEqual((hit.lane, hit.mode), (found.lane, found.mode))
            self.assertIsInstance(hit.score, float)
            self.assertTrue(hit.locator and hit.version_id and hit.excerpt)

    def test_hits_are_returned_in_the_lanes_own_rank_order(self):
        scores = [hit.score for hit in self.backend.search(self.case["common_query"], limit=10).hits]
        self.assertEqual(scores, sorted(scores))  # lexical bm25: lower ranks better, never normalized

    def test_the_limit_bounds_the_result(self):
        self.assertEqual(len(self.backend.search(self.case["common_query"], limit=1).hits), 1)

    def test_a_path_filter_is_applied_before_the_limit(self):
        every = self.backend.search(self.case["common_query"], limit=50).hits
        outside = [hit for hit in every if not hit.locator.startswith(self.case["path"] + "#")]
        self.assertTrue(outside, "the scenario needs a match outside the filtered path")
        found = self.backend.search(self.case["common_query"], limit=1, filters={"path": self.case["path"]})
        self.assertEqual(len(found.hits), 1)
        self.assertTrue(found.hits[0].locator.startswith(self.case["path"] + "#"))

    def test_a_version_pin_selects_only_that_versions_sections_before_the_limit(self):
        every = self.backend.search(self.case["common_query"], limit=50).hits
        last = every[-1]
        self.assertGreater(len({hit.version_id for hit in every}), 1)
        found = self.backend.search(self.case["common_query"], limit=1,
                                    filters={"versions": [last.version_id]})
        self.assertEqual([hit.version_id for hit in found.hits], [last.version_id])
        self.assertEqual(self.backend.search(self.case["common_query"], limit=5,
                                             filters={"versions": ["0" * 64]}).hits, ())

    def test_a_malformed_version_pin_is_refused(self):
        for versions in (["not-a-hash"], "0" * 64, [1]):
            with self.subTest(versions=versions), self.assertRaises(RetrieverFailure):
                self.backend.search(self.case["common_query"], limit=5, filters={"versions": versions})

    def test_low_confidence_modes_keep_rank_order_demote_or_exclude_before_the_limit(self):
        query = self.case["low_query"]
        included = self.backend.search(query, limit=1, filters={"confidence": "include"})
        self.assertEqual(included.hits[0].record["confidence"]["level"], "low")
        excluded = self.backend.search(query, limit=1, filters={"confidence": "exclude"})
        self.assertEqual([hit.record["confidence"]["level"] for hit in excluded.hits], ["normal"])
        self.assertGreaterEqual(excluded.excluded, 1)
        self.assertEqual(excluded.mode, "exclude")
        demoted = self.backend.search(query, limit=10, filters={"confidence": "last"})
        levels = [hit.record["confidence"]["level"] for hit in demoted.hits]
        self.assertEqual(levels, sorted(levels, key=lambda level: level == "low"))
        self.assertIn("low", levels)

    def test_a_search_emptied_by_exclusion_says_so_and_does_not_claim_absence(self):
        found = self.backend.search(self.case["low_query"], limit=5, filters={
            "confidence": "exclude", "path": self.case["low_path"]})
        self.assertEqual(found.hits, ())
        self.assertEqual(found.filtered["classification"], "low-confidence-excluded")

    def test_an_unknown_filter_or_mode_is_refused(self):
        for filters in ({"semantic": True}, {"confidence": "hide"}):
            with self.subTest(filters=filters), self.assertRaises(RetrieverFailure):
                self.backend.search(self.case["common_query"], limit=5, filters=filters)

    def test_absence_is_lexical_only_and_classifies_what_is_indexed(self):
        for key, classification in (("absent_query", "absent-corpus"), ("partial_query", "absent-partial"),
                                    ("uncombined_query", "present-uncombined")):
            with self.subTest(query=key):
                report = self.backend.absence(self.case[key])
                self.assertEqual(report["lane"], "lexical")
                self.assertEqual(report["classification"], classification)
                self.assertTrue(report["caveat"])
        self.assertEqual(self.backend.search(self.case["absent_query"], limit=5).hits, ())

    def test_absence_respects_the_same_scope_filters_as_search(self):
        report = self.backend.absence(self.case["common_query"], filters={"versions": ["0" * 64]})
        self.assertEqual((report["classification"], report["scope"]), ("absent-corpus", "versions"))
        scoped = self.backend.absence(self.case["common_query"], filters={"path": self.case["path"]})
        self.assertEqual(scoped["scope"], "path")

    def test_absence_refuses_what_search_refuses_instead_of_reporting_absence(self):
        for filters in ({"versions": "0" * 64}, {"versions": ["nope"]}, {"path": "documents/not-selected.md"},
                        {"confidence": "hide"}, {"semantic": True}):
            with self.subTest(filters=filters):
                with self.assertRaises(RetrieverFailure):
                    self.backend.search(self.case["common_query"], limit=5, filters=filters)
                with self.assertRaises(RetrieverFailure):
                    self.backend.absence(self.case["common_query"], filters=filters)

    def test_get_returns_exact_pieces_and_a_pinned_read_of_a_changed_version_is_stale(self):
        packet = self.backend.get(self.case["locator"])
        self.assertTrue(packet["pieces"])
        seen = packet["pieces"][0]["source_hash"]
        pinned = self.backend.get(self.case["locator"], expected_source_hash=seen)
        self.assertEqual(pinned, packet)
        stale = self.backend.get(self.case["locator"], expected_source_hash="0" * 64)
        self.assertEqual((stale["status"], stale["current_source_hash"]), ("stale", seen))
        self.assertNotIn("pieces", stale)

    def test_get_many_reports_a_stale_pin_per_request_and_reads_the_rest(self):
        packet = self.backend.get(self.case["locator"])
        seen = packet["pieces"][0]["source_hash"]
        other = self.case["other_locator"]
        many = self.backend.get_many([self.case["locator"], other],
                                     expected_source_hashes={self.case["locator"]: "0" * 64})
        first, second = many["requests"]
        self.assertEqual((first["status"], first["packet"]["current_source_hash"]), ("stale", seen))
        self.assertNotIn("status", second)
        self.assertTrue(second["packet"]["pieces"])

    def test_a_superseded_receipt_returns_its_replacement_and_no_text(self):
        requested, replacement = self.case["superseded"]
        packet = self.backend.get(requested)
        self.assertEqual((packet["status"], packet["replacement_document_locator"]), ("superseded", replacement))
        self.assertNotIn("pieces", packet)
        many = self.backend.get_many([requested])
        self.assertEqual(many["requests"][0]["status"], "superseded")

    def test_a_refused_read_is_a_coded_failure(self):
        with self.assertRaises(RetrieverFailure) as raised:
            self.backend.get("documents/not-selected.md#nothing")
        self.assertTrue(raised.exception.code)
