"""The local backend's section anchors equal docbank's, byte for byte (Kata dhtr).

``tests/docbank_anchor_golden/`` mirrors the synthetic golden fixture docbank commits at a pinned commit
(``tests.docbank_anchor_fixture``). Each case runs the local backend's anchor grammar over the rendition and
compares every anchor, leaf alias, heading path, content hash, line span and page/line fallback anchor with
docbank's expected file; ``parse_document`` (what the local index builds) must expose the same anchors.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from tests import docbank_anchor_backend, docbank_anchor_fixture as fixture, docbank_daemon
from tools.context_index import anchors, context_index as index, resolution


SECTION_KEYS = ("level", "anchor_id", "heading_slug", "heading_path", "content_sha256", "line_start", "line_end")


class MirrorIsPinned(unittest.TestCase):
    def test_the_mirror_matches_its_manifest_and_the_pin(self):
        self.assertEqual(fixture.verify_mirror(), [])

    def test_the_pin_check_against_a_docbank_checkout_catches_a_changed_file_and_accepts_the_pinned_one(self):
        """``verify_against_checkout`` is what ``python -m tests.docbank_anchor_fixture verify <checkout>`` runs
        against a real docbank clone; CI has none, so it runs here against a synthetic repository."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        repo = Path(directory.name)
        files = fixture.manifest()["files"]
        source = repo / fixture.SOURCE_DIR
        source.mkdir(parents=True)
        for name in files:
            (source / name).write_bytes((fixture.MIRROR / name).read_bytes())
        git = lambda *args: subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                                           env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
                                                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"})
        git("init", "-q")
        git("add", "-A")
        git("commit", "-q", "-m", "pinned")
        commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True,
                                text=True).stdout.strip()
        with mock.patch.object(fixture, "PINNED_COMMIT", commit):
            self.assertEqual(fixture.verify_against_checkout(repo), [])
            changed = next(iter(files))
            (source / changed).write_bytes(b"changed")
            git("commit", "-qam", "drift")
            drifted = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                                     capture_output=True, text=True).stdout.strip()
        with mock.patch.object(fixture, "PINNED_COMMIT", drifted):
            self.assertEqual(fixture.verify_against_checkout(repo), ["differs from docbank at the pin: " + changed])


class AnchorContract:
    """Behavior every backend's section anchors must show: the shared fixture's anchors, aliases, heading paths,
    content hashes, line spans and fallback anchors. Hook: ``anchors_for(text)`` returns ``{"sections": [...],
    "fallback_anchors": [...]}`` for one golden rendition."""

    def anchors_for(self, text):
        raise NotImplementedError

    def test_every_golden_case_matches_the_backends_anchors(self):
        cases = fixture.cases()
        self.assertGreaterEqual(len(cases), 9)
        for name, text, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(expected["grammar"], "docbank-section-anchor/v1")
                found = self.anchors_for(text)
                want = [{key: section.get(key) for key in SECTION_KEYS} for section in expected["sections"]]
                got = [{key: section.get(key) for key in SECTION_KEYS} for section in found["sections"]]
                self.assertEqual(got, want)
                self.assertEqual(found["fallback_anchors"], expected["fallback_anchors"])


class LocalAnchorsEqualDocbank(AnchorContract, unittest.TestCase):
    def anchors_for(self, text):
        return anchors.describe(text)

    def test_the_resolver_hashes_a_document_as_the_fixture_does_without_the_envelope(self):
        for name, text, expected in fixture.cases():
            with self.subTest(case=name):
                self.assertEqual(resolution.section_hash(text), expected["sections"][0]["content_sha256"])

    def test_the_local_index_exposes_each_heading_anchor_and_leaf_alias(self):
        for name, text, expected in fixture.cases():
            with self.subTest(case=name):
                nodes, aliases, _, _ = index.parse_document(name + ".md", text)
                headings = [section for section in expected["sections"] if section["level"]]
                built = [node for node in nodes if node["kind"] == "heading"]
                self.assertEqual([node["anchor"] for node in built], [section["anchor_id"] for section in headings])
                for node, section in zip(built, headings):
                    if section.get("heading_slug"):
                        self.assertIn(section["heading_slug"], node["aliases"])
                        self.assertEqual(aliases[section["heading_slug"]], nodes.index(node))
                    self.assertEqual(aliases[section["anchor_id"]], nodes.index(node))

    def test_the_retired_flat_numbered_slugs_are_not_indexed_and_current_anchors_are_exact(self):
        """Owner scope 2026-12-17: earlier indexes numbered repeated headings over the whole document
        (``notes-1``). That recovery is retired; only current anchors and current grammar aliases name sections."""
        text = dict((name, text) for name, text, _ in fixture.cases())["nested-collisions"]
        nodes, aliases, _, _ = index.parse_document("nested-collisions.md", text)
        by_anchor = {node["anchor"]: number for number, node in enumerate(nodes)}
        for retired in ("notes-1", "setup-1", "notes-3"):
            self.assertNotIn(retired, aliases)
        for anchor, number in by_anchor.items():  # every current anchor names its own section
            self.assertEqual(aliases[anchor], number)
        self.assertEqual(aliases["notes-2"], by_anchor["guide/usage/notes-2"])  # a current leaf alias
        self.assertEqual(aliases["setup-2"], by_anchor["guide/setup-2"])

    def test_a_leaf_alias_never_takes_a_name_from_another_sections_anchor(self):
        text = "# Guide\n\n## Notes\n\none\n\n## Notes\n\ntwo\n\n# Appendix\n\n## Notes\n\nthree\n"
        nodes, aliases, _, _ = index.parse_document("guide.md", text)
        by_anchor = {node["anchor"]: number for number, node in enumerate(nodes)}
        self.assertEqual(aliases["notes-2"], by_anchor["guide/notes-2"])
        self.assertNotIn("notes-1", aliases)
        for anchor in ("guide/notes", "guide/notes-2", "appendix/notes"):
            self.assertEqual(aliases[anchor], by_anchor[anchor])
        for node in nodes:  # no alias is also another section's anchor
            self.assertFalse(set(node["aliases"]) & {other["anchor"] for other in nodes if other is not node})


@unittest.skipUnless(docbank_daemon.binary(), docbank_daemon.SKIP)
class DocbankOutlineEqualsTheLocalGrammar(unittest.TestCase):
    """For each golden source, uploaded to a scratch daemon, docbank's own outline and citation resolver give the
    anchors, heading paths, content hashes, line spans and fallback anchors that this repository's grammar finds in
    the rendition docbank returns (Kata ghvn). docbank sanitizes the text it renders, so the rendition is not the
    golden file byte for byte; the golden files themselves are pinned by ``docbank``'s ``TestSectionAnchorGoldenV1``."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.daemon = docbank_daemon.Daemon(extra_config=docbank_daemon.RENDITION_CONFIG)
        cls.addClassCleanup(cls.daemon.stop)
        cls.backend = docbank_anchor_backend.DocbankAnchors(cls.daemon)

    def test_every_golden_source_has_the_same_anchors_in_docbank_and_in_the_local_grammar(self):
        for name, text, _ in fixture.cases():
            if text.startswith("---\ndocbank:"):
                continue  # a ready-made envelope is not a source document
            with self.subTest(case=name):
                found, rendition = self.backend.read(text)
                local = anchors.describe(rendition)
                got = [{key: section.get(key) for key in SECTION_KEYS} for section in found["sections"]]
                want = [{key: section.get(key) for key in SECTION_KEYS} for section in local["sections"]]
                self.assertEqual(got, want)
                self.assertEqual(found["fallback_anchors"], local["fallback_anchors"])


if __name__ == "__main__":
    unittest.main()
