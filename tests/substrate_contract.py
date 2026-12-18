"""Reusable contract tests for substrate ports (Kata abte).

A backend's test module mixes a contract class into ``unittest.TestCase`` and fills in the hooks::

    class LocalBackupContract(BackupContract, unittest.TestCase):
        def make_backend(self): ...
        def prepare_instance(self, root): ...
        def corrupt(self, output): ...

The contract classes are mixins, not test cases, so importing them here never runs them on their own.
Every case works in temporary workspaces that ``SubstrateContract`` creates and removes. No contract
reads source document text, and no case depends on a backend's file layout except through the hooks.
``DocumentStoreContract`` covers the document store (Kata 54rw). ``ExtractorContract`` (Kata haa0) takes a
``Fixture`` per format a backend claims. ``RetrieverContract`` (Kata qmpw) takes a ``scenario`` hook describing
a small synthetic corpus.
"""
import hashlib
from pathlib import Path
import tempfile

from tools.substrate.errors import (
    BackupFailure, CURSOR_EXPIRED, DIGEST_MISMATCH, DocumentStoreFailure, ExtractionFailure,
    INTEGRITY_MISMATCH, OUTPUT_EXISTS, OUTPUT_INSIDE_INSTANCE, RetrieverFailure, SUPERSESSION_REFUSED, UNKNOWN_DOCUMENT, UNKNOWN_VERSION)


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


class DocumentStoreContract(SubstrateContract):
    """Behavior every ``DocumentStore`` backend must show.

    Hooks: ``provenance(key, supersedes=None)`` returns a provenance mapping that makes the backend store
    ``content`` as the document named ``key`` (a short unique string; ``supersedes`` is a version ID), and
    ``tamper(version)`` damages the retained bytes of ``version`` so that integrity checks must fail.
    The contract uses synthetic bytes only.
    """

    def provenance(self, key, supersedes=None):
        raise NotImplementedError

    def tamper(self, version):
        raise NotImplementedError

    def setUp(self):
        super().setUp()
        self.store = self.make_backend()

    def put(self, key, content, *, supersedes=None, expected=None):
        digest = hashlib.sha256(content).hexdigest() if expected is None else expected
        return self.store.put(content, expected_sha256=digest, provenance=self.provenance(key, supersedes))

    def feed(self):
        """Every version ID in the change feed, read from the beginning in pages of one."""
        seen, cursor = [], None
        while True:
            page = self.store.changes(cursor, limit=1)
            if not page.changes:
                return seen
            seen.extend(page.changes)
            cursor = page.cursor

    def test_put_returns_a_version_that_reads_back_and_verifies(self):
        version = self.put("alpha", b"synthetic alpha one\n")
        self.assertEqual(version.sha256, hashlib.sha256(b"synthetic alpha one\n").hexdigest())
        self.assertEqual(version.size, len(b"synthetic alpha one\n"))
        self.assertIsNone(version.superseded_by)
        self.assertEqual(self.store.get_version(version.version_id), version)
        self.assertEqual(self.store.read(version.version_id), b"synthetic alpha one\n")
        self.assertIs(self.store.verify_integrity(version.version_id), True)
        self.assertEqual(self.store.versions(version.document_id), [version])

    def test_a_digest_mismatch_is_rejected_and_stores_nothing(self):
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.put("alpha", b"synthetic alpha one\n", expected=hashlib.sha256(b"other").hexdigest())
        self.assertEqual(raised.exception.code, DIGEST_MISMATCH)
        self.assertEqual(self.store.changes(None).changes, ())

    def test_putting_the_same_document_twice_is_one_version(self):
        first = self.put("alpha", b"synthetic alpha one\n")
        again = self.put("alpha", b"synthetic alpha one\n")
        self.assertEqual(again, first)
        self.assertEqual(len(self.store.versions(first.document_id)), 1)
        self.assertEqual(self.feed(), [first.version_id])

    def test_a_reingest_with_new_bytes_supersedes_the_earlier_version(self):
        first = self.put("alpha", b"synthetic alpha one\n")
        second = self.put("alpha-2", b"synthetic alpha two\n", supersedes=first.version_id)
        self.assertEqual(second.document_id, first.document_id)
        self.assertIsNone(second.superseded_by)
        chain = self.store.versions(first.document_id)
        self.assertEqual([v.version_id for v in chain], [first.version_id, second.version_id])
        self.assertEqual(chain[0].superseded_by, second.version_id)
        self.assertEqual(self.store.read(first.version_id), b"synthetic alpha one\n")
        self.assertEqual(self.store.read(second.version_id), b"synthetic alpha two\n")

    def test_a_chain_of_three_keeps_its_order_and_one_document_identity(self):
        a = self.put("alpha", b"synthetic one\n")
        b = self.put("alpha-2", b"synthetic two\n", supersedes=a.version_id)
        c = self.put("alpha-3", b"synthetic three\n", supersedes=b.version_id)
        chain = self.store.versions(c.document_id)
        self.assertEqual([v.version_id for v in chain], [a.version_id, b.version_id, c.version_id])
        self.assertEqual({v.document_id for v in chain}, {a.document_id})
        self.assertEqual([v.superseded_by for v in chain], [b.version_id, c.version_id, None])

    def test_the_same_bytes_under_another_name_are_a_separate_document_and_leave_the_first_intact(self):
        first = self.put("alpha", b"synthetic shared bytes\n")
        moved = self.put("moved-alpha", b"synthetic shared bytes\n")
        self.assertNotEqual(moved.version_id, first.version_id)
        self.assertNotEqual(moved.document_id, first.document_id)
        self.assertEqual(moved.sha256, first.sha256)
        for version in (first, moved):
            self.assertIs(self.store.verify_integrity(version.version_id), True)
            self.assertIsNone(self.store.get_version(version.version_id).superseded_by)

    def test_supersession_is_idempotent_and_a_version_is_superseded_only_once(self):
        a = self.put("alpha", b"synthetic one\n")
        b = self.put("alpha-2", b"synthetic two\n", supersedes=a.version_id)
        c = self.put("alpha-3", b"synthetic three\n", supersedes=b.version_id)
        self.assertEqual(self.store.mark_superseded(a.version_id, b.version_id).superseded_by, b.version_id)
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.store.mark_superseded(a.version_id, c.version_id)  # a already has a successor
        self.assertEqual(raised.exception.code, SUPERSESSION_REFUSED)
        self.assertEqual([v.superseded_by for v in self.store.versions(a.document_id)],
                         [b.version_id, c.version_id, None])

    # A bank that records a replacement between two documents (docbank's node-level supersession) sets this.
    cross_document_supersession = False

    def test_versions_of_different_documents_cannot_supersede_each_other(self):
        if self.cross_document_supersession:
            self.skipTest("this backend declares replacement between documents")
        old = self.put("alpha", b"synthetic old\n")
        other = self.put("beta", b"synthetic other\n")
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.store.mark_superseded(old.version_id, other.version_id)
        self.assertEqual(raised.exception.code, SUPERSESSION_REFUSED)
        self.assertIsNone(self.store.get_version(old.version_id).superseded_by)

    def test_supersession_refuses_a_cycle_a_self_link_and_an_unknown_version(self):
        old = self.put("alpha", b"synthetic old\n")
        new = self.put("alpha-2", b"synthetic new\n", supersedes=old.version_id)
        cases = ((new.version_id, old.version_id, SUPERSESSION_REFUSED),
                 (old.version_id, old.version_id, SUPERSESSION_REFUSED),
                 (old.version_id, "A-missing-version", UNKNOWN_VERSION))
        for old_id, new_id, code in cases:
            with self.subTest(old=old_id, new=new_id), self.assertRaises(DocumentStoreFailure) as raised:
                self.store.mark_superseded(old_id, new_id)
            self.assertEqual(raised.exception.code, code)

    def test_changed_retained_bytes_fail_integrity_and_are_never_read_back(self):
        damaged = self.put("alpha", b"synthetic alpha one\n")
        intact = self.put("beta", b"synthetic beta one\n")
        self.tamper(damaged)
        self.assertIs(self.store.verify_integrity(damaged.version_id), False)
        with self.assertRaises(DocumentStoreFailure) as raised:
            self.store.read(damaged.version_id)
        self.assertEqual(raised.exception.code, INTEGRITY_MISMATCH)
        self.assertIs(self.store.verify_integrity(intact.version_id), True)
        self.assertEqual(self.store.read(intact.version_id), b"synthetic beta one\n")

    def test_unknown_versions_and_documents_are_refused_with_a_code(self):
        for call, code in ((lambda: self.store.get_version("A-missing"), UNKNOWN_VERSION),
                           (lambda: self.store.read("A-missing"), UNKNOWN_VERSION),
                           (lambda: self.store.verify_integrity("A-missing"), UNKNOWN_VERSION),
                           (lambda: self.store.versions("A-missing"), UNKNOWN_DOCUMENT)):
            with self.subTest(code=code), self.assertRaises(DocumentStoreFailure) as raised:
                call()
            self.assertEqual(raised.exception.code, code)

    def test_the_change_feed_lists_each_change_once_and_resumes_from_its_cursor(self):
        self.assertEqual(self.store.changes(None).changes, ())
        first = self.put("alpha", b"synthetic one\n")
        page = self.store.changes(None)
        self.assertEqual(page.changes, (first.version_id,))
        self.assertEqual(self.store.changes(page.cursor).changes, ())
        second = self.put("alpha-2", b"synthetic two\n", supersedes=first.version_id)
        later = self.store.changes(page.cursor)
        self.assertIn(second.version_id, later.changes)
        self.assertIn(first.version_id, later.changes)  # its superseded_by changed
        self.assertEqual(self.store.changes(later.cursor).changes, ())

    def test_the_change_feed_pages_without_loss_or_repeats(self):
        made = [self.put(f"doc-{n}", f"synthetic {n}\n".encode()).version_id for n in range(3)]
        self.assertEqual(self.feed(), made)

    def test_a_cursor_from_another_store_or_malformed_is_expired_not_silently_restarted(self):
        self.put("alpha", b"synthetic one\n")
        cursor = self.store.changes(None).cursor
        elsewhere = self.make_backend()
        for bad in (cursor, "not-a-cursor"):
            with self.subTest(cursor=bad), self.assertRaises(DocumentStoreFailure) as raised:
                elsewhere.changes(bad)
            self.assertEqual(raised.exception.code, CURSOR_EXPIRED)


class Fixture:
    """One synthetic input for a format an ``Extractor`` claims, and what reading it must yield.

    ``expect_text`` is a snippet the extracted text contains; ``reasons`` the confidence reason codes of its
    rendition; ``pages`` the page numbers it reports; ``metadata`` properties it must report; ``refused`` an
    input of the same format that must be refused, as ``(content, name, code)``.
    """

    def __init__(self, format, name, content, expect_text, *, reasons=(), pages=(), metadata=None,
                 refused=None):
        self.format, self.name, self.content, self.expect_text = format, name, content, expect_text
        self.reasons, self.pages, self.metadata, self.refused = tuple(reasons), tuple(pages), metadata or {}, refused


class ExtractorContract(SubstrateContract):
    """Behavior every ``Extractor`` backend must show. Hooks: ``fixtures`` (a ``Fixture`` per claimed format,
    inside ``using_fixtures`` when a format needs its runtime faked) and ``expected_engine``.

    Every capability a backend declares for a format is exercised against that format's fixture, so a
    declared capability with no passing fixture fails here (the contract of Kata efa2's matrix).
    """

    def fixtures(self):
        raise NotImplementedError

    def expected_engine(self, format):
        """The engine identity a rendition of ``format`` must carry."""
        raise NotImplementedError

    def using_fixtures(self):
        """A context manager active around every case (default: none); a hook may fake a runtime here."""
        import contextlib
        return contextlib.nullcontext()

    def setUp(self):
        super().setUp()
        self.backend = self.make_backend()
        self.by_format = {fixture.format: fixture for fixture in self.fixtures()}
        context = self.using_fixtures()
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)

    def version(self, content, name=""):
        """The retained version of ``content`` (a backend whose versions live in a bank retains it here, under
        ``name``)."""
        import hashlib
        from tools.substrate.values import Version
        return Version("v-" + hashlib.sha256(content).hexdigest()[:8], "d-1",
                       hashlib.sha256(content).hexdigest(), len(content))

    def read(self, fixture):
        return self.backend.extract(self.version(fixture.content, fixture.name), fixture.content,
                                    format=fixture.format, name=fixture.name)

    def each(self, check):
        """Run ``check(format, fixture)`` for every claimed format, each as its own sub-test."""
        for format in sorted(self.backend.capabilities()):
            with self.subTest(format=format):
                check(format, self.by_format[format])

    def test_capabilities_name_known_capabilities_and_every_format_has_a_fixture(self):
        from tools.substrate.ports import CAPABILITIES
        claimed = self.backend.capabilities()
        self.assertTrue(claimed)
        for format, capabilities in claimed.items():
            self.assertTrue(capabilities and capabilities <= set(CAPABILITIES), format)
            self.assertIn(format, self.by_format, "a claimed format needs a fixture")
        self.assertLessEqual(set(self.by_format), set(claimed))

    def test_detect_recognises_each_claimed_format_from_its_fixture(self):
        def check(format, fixture):
            if "detect" in self.backend.capabilities()[format]:
                detected = self.backend.detect(fixture.content, name=fixture.name)
                self.assertEqual((detected.format, detected.refusal), (format, None))
        self.each(check)

    def test_extract_binds_a_rendition_to_its_version_with_an_engine_and_reasons(self):
        def check(format, fixture):
            version = self.version(fixture.content, fixture.name)
            rendition = self.read(fixture)
            self.assertEqual((rendition.version_id, rendition.format), (version.version_id, format))
            self.assertEqual(rendition.engine, self.expected_engine(format))
            self.assertEqual(rendition.confidence_reasons, fixture.reasons)
            self.assertRegex(rendition.sha256, r"^[0-9a-f]{64}$")
            self.assertEqual(self.read(fixture).sha256, rendition.sha256)
        self.each(check)

    def test_text_is_read_from_the_rendition(self):
        def check(format, fixture):
            if "text" in self.backend.capabilities()[format]:
                self.assertIn(fixture.expect_text, self.backend.text(self.read(fixture)))
        self.each(check)

    def test_pages_and_metadata_are_reported_only_where_claimed(self):
        def check(format, fixture):
            rendition = self.read(fixture)
            capabilities = self.backend.capabilities()[format]
            if "pages" in capabilities:
                self.assertEqual(tuple(self.backend.pages(rendition)), fixture.pages)
            else:
                self.assertEqual(tuple(self.backend.pages(rendition)), ())
            if "metadata" in capabilities:
                self.assertEqual(dict(self.backend.metadata(rendition)), fixture.metadata)
            else:
                self.assertEqual(dict(self.backend.metadata(rendition)), {})
        self.each(check)

    def test_retain_refuses_content_that_is_not_the_retained_version(self):
        from tools.substrate.errors import VERSION_MISMATCH
        def check(format, fixture):
            if "retain" in self.backend.capabilities()[format]:
                version = self.version(fixture.content, fixture.name)  # names the fixture's bytes, not the altered ones
                with self.assertRaises(ExtractionFailure) as raised:
                    self.backend.extract(version, fixture.content + b" ", format=format, name=fixture.name)
                self.assertEqual(raised.exception.code, VERSION_MISMATCH)
        self.each(check)

    def test_a_refused_input_raises_a_coded_failure(self):
        def check(format, fixture):
            if fixture.refused is None:
                return
            content, name, code = fixture.refused
            with self.assertRaises(ExtractionFailure) as raised:
                self.backend.extract(self.version(content, name), content, format=format, name=name)
            self.assertEqual(raised.exception.code, code)
        self.each(check)

    def test_an_unclaimed_format_is_unsupported(self):
        from tools.substrate.errors import UNSUPPORTED_FORMAT
        with self.assertRaises(ExtractionFailure) as raised:
            self.backend.extract(self.version(b"x"), b"x", format="not-a-format")
        self.assertEqual(raised.exception.code, UNSUPPORTED_FORMAT)
        with self.assertRaises(ExtractionFailure):
            self.backend.available("not-a-format")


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
    - ``superseded``: ``(requested_locator, replacement_document)`` for a receipt a selected one replaced;
    - ``missing_locator``: a locator in a selected document whose anchor no section has;
    - ``claim``: ``(locator whose anchor is gone, quote, locator of the one section that holds the quote)``.
    """

    def score_direction(self, lane):
        """``"lower"`` when a smaller raw score ranks better in ``lane`` (FTS5 bm25), ``"higher"`` when a
        larger one does. Scores are never normalized across lanes, so each backend declares its own."""
        raise NotImplementedError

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
        found = self.backend.search(self.case["common_query"], limit=10)
        scores = [hit.score for hit in found.hits]
        direction = self.score_direction(found.lane)
        self.assertIn(direction, ("lower", "higher"))
        self.assertEqual(scores, sorted(scores, reverse=direction == "higher"))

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

    def test_outline_lists_the_headings_under_a_locator(self):
        outline = self.backend.outline(self.case["locator"])
        self.assertEqual(outline["command"], "outline")

    def test_get_with_an_offset_returns_one_page_and_a_bad_offset_is_refused(self):
        whole = self.backend.get(self.case["locator"])
        page = self.backend.get(self.case["locator"], offset=0)
        self.assertTrue(page["pieces"])
        self.assertEqual(page["page"]["offset"], 0)
        self.assertNotIn("page", whole)
        with self.assertRaises(RetrieverFailure):
            self.backend.get(self.case["locator"], offset=10 ** 9)

    def test_get_and_get_many_refuse_an_unknown_format(self):
        for call in (lambda: self.backend.get(self.case["locator"], format="verbose"),
                     lambda: self.backend.get_many([self.case["locator"]], format="verbose")):
            with self.assertRaises(RetrieverFailure) as raised:
                call()
            self.assertTrue(raised.exception.code)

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

    def test_resolve_an_exact_anchor_returns_its_anchor_tier_and_content_hash(self):
        found = self.backend.resolve(self.case["locator"])
        self.assertEqual((found["status"], found["tier"]), ("resolved", "anchor"))
        self.assertEqual(found["resolved_locator"], self.case["locator"])
        self.assertEqual(found["resolved_anchor"], self.case["locator"].partition("#")[2])
        self.assertRegex(found["content_sha256"], "^[0-9a-f]{64}$")
        self.assertNotIn("pieces", found)
        pinned = self.backend.resolve(self.case["locator"], expected_content_sha256=found["content_sha256"])
        self.assertEqual(pinned, found)

    def test_resolve_a_missing_anchor_is_typed_missing_and_returns_no_neighbour(self):
        found = self.backend.resolve(self.case["missing_locator"])
        self.assertEqual((found["status"], found["tier"]), ("missing", None))
        self.assertIsNone(found["resolved_locator"])
        self.assertNotIn("content_sha256", found)

    def test_resolve_a_changed_content_hash_is_typed_stale_with_the_current_hash_and_no_text(self):
        current = self.backend.resolve(self.case["locator"])["content_sha256"]
        found = self.backend.resolve(self.case["locator"], expected_content_sha256="0" * 64)
        self.assertEqual((found["status"], found["current_content_sha256"]), ("stale", current))
        self.assertEqual(found["tier"], "anchor")  # how it was found; the text is what changed
        self.assertNotIn("pieces", found)
        self.assertNotIn("content_sha256", found)

    def test_resolve_refuses_a_malformed_hash_and_an_unselected_document(self):
        with self.assertRaises(RetrieverFailure):
            self.backend.resolve(self.case["locator"], expected_content_sha256="nope")
        with self.assertRaises(RetrieverFailure):
            self.backend.resolve("documents/not-selected.md#nothing")

    def test_resolve_follows_a_quote_to_the_one_section_that_holds_it_when_the_anchor_is_gone(self):
        locator, quote, expected = self.case["claim"]
        self.assertEqual(self.backend.resolve(locator)["status"], "missing")
        found = self.backend.resolve(locator, claim=quote)
        self.assertEqual((found["status"], found["tier"], found["resolved_locator"]),
                         ("resolved", "claim-quote", expected))
        self.assertEqual(self.backend.resolve(locator, claim="a sentence no section holds")["status"], "missing")

    def test_a_returned_locator_resolves_to_itself_and_never_names_a_backend_chunk(self):
        for hit in self.backend.search(self.case["common_query"], limit=20).hits:
            with self.subTest(locator=hit.locator):
                found = self.backend.resolve(hit.locator)
                self.assertEqual((found["status"], found["tier"], found["resolved_locator"]),
                                 ("resolved", "anchor", hit.locator))
