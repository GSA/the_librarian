"""Reusable contract tests for substrate ports (Kata abte).

A backend's test module mixes a contract class into ``unittest.TestCase`` and fills in the hooks::

    class LocalBackupContract(BackupContract, unittest.TestCase):
        def make_backend(self): ...
        def prepare_instance(self, root): ...
        def corrupt(self, output): ...

The contract classes are mixins, not test cases, so importing them here never runs them on their own.
Every case works in temporary workspaces that ``SubstrateContract`` creates and removes. No contract
reads source document text, and no case depends on a backend's file layout except through the hooks.
``ExtractorContract`` (Kata haa0) takes a ``Fixture`` per format a backend claims. Sibling Katas add the contracts
for the other ports next to these.
"""
from pathlib import Path
import tempfile

from tools.substrate.errors import BackupFailure, ExtractionFailure, OUTPUT_EXISTS, OUTPUT_INSIDE_INSTANCE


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

    def version(self, content):
        import hashlib
        from tools.substrate.values import Version
        return Version("v-" + hashlib.sha256(content).hexdigest()[:8], "d-1",
                       hashlib.sha256(content).hexdigest(), len(content))

    def read(self, fixture):
        return self.backend.extract(self.version(fixture.content), fixture.content,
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
            version = self.version(fixture.content)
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
                version = self.version(fixture.content)  # names the fixture's bytes, not the altered ones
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
                self.backend.extract(self.version(content), content, format=format, name=name)
            self.assertEqual(raised.exception.code, code)
        self.each(check)

    def test_an_unclaimed_format_is_unsupported(self):
        from tools.substrate.errors import UNSUPPORTED_FORMAT
        with self.assertRaises(ExtractionFailure) as raised:
            self.backend.extract(self.version(b"x"), b"x", format="not-a-format")
        self.assertEqual(raised.exception.code, UNSUPPORTED_FORMAT)
        with self.assertRaises(ExtractionFailure):
            self.backend.available("not-a-format")
