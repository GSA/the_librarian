"""The local backend's section anchors equal docbank's, byte for byte (Kata dhtr).

``tests/docbank_anchor_golden/`` mirrors the synthetic golden fixture docbank commits at a pinned commit
(``tests.docbank_anchor_fixture``). Each case runs the local backend's anchor grammar over the rendition and
compares every anchor, leaf alias, heading path, content hash, line span and page/line fallback anchor with
docbank's expected file; ``parse_document`` (what the local index builds) must expose the same anchors.
"""
import os
import unittest

from tests import docbank_anchor_fixture as fixture
from tools.context_index import anchors, context_index as index, resolution


class MirrorIsPinned(unittest.TestCase):
    def test_the_mirror_matches_its_manifest_and_the_pin(self):
        self.assertEqual(fixture.verify_mirror(), [])

    def test_the_mirror_equals_docbank_at_the_pinned_commit(self):
        checkout = os.environ.get("DOCBANK_CHECKOUT")
        if not checkout:
            self.skipTest("set DOCBANK_CHECKOUT to a docbank checkout to compare the mirror with the pinned commit")
        self.assertEqual(fixture.verify_against_checkout(checkout), [])


class LocalAnchorsEqualDocbank(unittest.TestCase):
    def test_every_golden_case_matches_the_local_grammar(self):
        cases = fixture.cases()
        self.assertGreaterEqual(len(cases), 9)
        for name, text, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(expected["grammar"], "docbank-section-anchor/v1")
                found = anchors.describe(text)
                want = [{key: section.get(key) for key in
                         ("level", "anchor_id", "heading_slug", "heading_path", "content_sha256",
                          "line_start", "line_end")} for section in expected["sections"]]
                got = [{key: section.get(key) for key in want[0]} for section in found["sections"]]
                self.assertEqual(got, want)
                self.assertEqual(found["fallback_anchors"], expected["fallback_anchors"])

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

    def test_every_flat_slug_an_earlier_index_gave_still_names_the_same_section(self):
        text = dict((name, text) for name, text, _ in fixture.cases())["nested-collisions"]
        nodes, aliases, _, _ = index.parse_document("nested-collisions.md", text)
        before = {"guide": "guide", "setup": "guide/setup", "notes": "guide/setup/notes", "usage": "guide/usage",
                  "notes-1": "guide/usage/notes", "notes-2": "guide/usage/notes-2", "setup-1": "guide/setup-2",
                  "appendix": "appendix", "notes-3": "appendix/notes"}
        by_anchor = {node["anchor"]: number for number, node in enumerate(nodes)}
        self.assertEqual({flat: aliases[flat] for flat in before},
                         {flat: by_anchor[anchor] for flat, anchor in before.items()})

    @unittest.skip("docbank retriever backend lands in Kata ezpw; docbank's own TestSectionAnchorGoldenV1 "
                   "(document/section_anchors_test.go) pins this same fixture at the pinned commit")
    def test_the_docbank_backend_matches_the_golden_fixture(self):
        raise NotImplementedError


if __name__ == "__main__":
    unittest.main()
