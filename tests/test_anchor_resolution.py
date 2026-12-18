"""Section anchors and citation resolution on synthetic documents (Kata dhtr, Carbon review of #173).

Covers the cases the shared golden fixture does not: repeated headings whose retired numbered slugs are no
longer indexed, a quote fallback that must not reach the whole document or a neighbour, a section hash that must
equal docbank's whatever precedes the heading, and the block rules of the pinned Goldmark parser
(``tests/docbank_anchor_cases``: inputs plus the sections docbank's grammar finds at the pinned commit)."""
import json
from pathlib import Path
import sqlite3
import unittest

from tests import docbank_anchor_fixture as fixture
from tests.support import WorkspaceCase
from tools.context_index import anchors, context_index as index, packets, resolution

CASES = Path(__file__).parent / "docbank_anchor_cases"
KEYS = ("level", "anchor_id", "heading_slug", "heading_path", "content_sha256", "line_start", "line_end")
THREE = "# Notes\n\nfirst text\n\n# Notes\n\nsecond text\n\n# Notes\n\nthird text\n"


class Indexed(WorkspaceCase):
    def indexed(self, text, name="d.md"):
        (self.root / "documents").mkdir(exist_ok=True)
        (self.root / "documents" / name).write_text(text)
        self.config["documents"] = [{"path": f"documents/{name}", "role": "toolkit-documentation", "context": []}]
        self.build()
        connection = index.readonly(self.db)
        self.addCleanup(connection.close)
        return connection

    def read(self, connection, locator, **pins):
        return packets.packet(connection, index.load_manifest(self.manifest, self.root)[0], locator, 30000,
                              root=self.root, **pins)


class RepeatedHeadings(Indexed):
    """Owner scope 2026-12-17: the numbered slugs earlier indexes gave repeated headings are retired. Current
    canonical anchors are exact, a retired number is missing (or found by its quote), and an old number that is
    a current anchor is guarded by the hash pins, never presented as the old heading."""

    def test_current_numbered_anchors_are_exact_and_retired_numbers_are_missing(self):
        connection = self.indexed(THREE)
        for anchor, text in (("notes", "first text"), ("notes-2", "second text"), ("notes-3", "third text")):
            with self.subTest(anchor=anchor):
                found = resolution.resolve(connection, "documents/d.md#" + anchor, root=self.root)
                self.assertEqual((found["status"], found["tier"], found["resolved_anchor"]),
                                 ("resolved", "anchor", anchor))
                self.assertIn(text, self.read(connection, "documents/d.md#" + anchor)["pieces"][0]["text"])
        retired = resolution.resolve(connection, "documents/d.md#notes-1", root=self.root)
        self.assertEqual((retired["status"], retired["resolved_locator"]), ("missing", None))
        with self.assertRaisesRegex(index.IndexError_, "not indexed"):
            self.read(connection, "documents/d.md#notes-1")

    def test_an_old_citation_that_now_names_another_heading_is_stale_when_it_carries_a_hash_pin(self):
        """The old ``notes-2`` was the third ``Notes``; it is the second's current anchor. A citation saved with the
        third's content hash or the old source hash never reads the second's text as the third's."""
        old = self.indexed(THREE, "old.md")
        third = resolution.resolve(old, "documents/old.md#notes-3", root=self.root)["content_sha256"]
        current = self.indexed(THREE.replace("first text", "first text, edited"), "d.md")
        found = resolution.resolve(current, "documents/d.md#notes-2", expected_content_sha256=third, root=self.root)
        self.assertEqual((found["status"], "content_sha256" in found), ("stale", False))
        self.assertNotIn("pieces", found)
        pinned = self.read(current, "documents/d.md#notes-2",
                           expected_source_hash=old.execute("SELECT hash FROM documents").fetchone()[0])
        self.assertEqual(pinned["status"], "stale")
        self.assertNotIn("pieces", pinned)

    def test_a_quote_finds_the_heading_a_vanished_number_meant(self):
        connection = self.indexed(THREE)
        gone = resolution.resolve(connection, "documents/d.md#notes-1", claim="third text", root=self.root)
        self.assertEqual((gone["status"], gone["tier"], gone["resolved_locator"]),
                         ("resolved", "claim-quote", "documents/d.md#notes-3"))
        self.assertEqual(resolution.resolve(connection, "documents/d.md#notes-1", claim="no such words",
                                            root=self.root)["status"], "missing")
        self.assertEqual(resolution.resolve(connection, "documents/d.md#notes-1", claim="text",
                                            root=self.root)["status"], "missing")  # three sections hold it

    def test_nested_repeats_use_the_current_hierarchical_anchors_and_aliases(self):
        connection = self.indexed("# Guide\n\n## Notes\n\none\n\n## Notes\n\ntwo\n\n# Appendix\n\n## Notes\n\nthree\n")
        for locator, anchor in (("guide/notes-2", "guide/notes-2"), ("appendix/notes", "appendix/notes"),
                                ("notes-2", "guide/notes-2")):
            found = resolution.resolve(connection, "documents/d.md#" + locator, root=self.root)
            self.assertEqual(found["resolved_locator"], "documents/d.md#" + anchor)
        self.assertEqual(resolution.resolve(connection, "documents/d.md#notes-1", root=self.root)["status"],
                         "missing")


class QuoteFallbackStaysInsideSections(Indexed):
    """Carbon 2 and 3: the fallback never answers with the document, a neighbour or an ambiguous match, and it
    reads a section's own text wherever an anchored table row sits in it."""

    def resolve(self, connection, claim, anchor="gone"):
        return resolution.resolve(connection, "documents/d.md#" + anchor, claim=claim, root=self.root)

    def test_text_before_the_first_heading_is_found_only_as_its_own_preamble_line(self):
        """Carbon 2 stands: the document node never answers a missing anchor. Since Kata a2kx the preamble's
        lines are sections, so a quote held by exactly one of them names that line and nothing wider."""
        connection = self.indexed("Preamble holds the claim text.\n\n# Other\n\nNothing.\n")
        found = self.resolve(connection, "Preamble holds the claim text")
        self.assertEqual((found["status"], found["tier"], found["resolved_locator"]),
                         ("resolved", "claim-quote", "documents/d.md#line-1"))
        self.assertEqual(self.resolve(connection, "Preamble holds the claim text. Nothing")["status"], "missing")
        headingless = self.indexed("Only a preamble holds the claim text.\nSecond line holds other words.\n", "e.md")
        found = resolution.resolve(headingless, "documents/e.md#gone", claim="Only a preamble holds the claim",
                                   root=self.root)
        self.assertEqual(found["resolved_locator"], "documents/e.md#line-1")
        across = resolution.resolve(headingless, "documents/e.md#gone", claim="claim text. Second line",
                                    root=self.root)  # a claim across two lines names no one line, not the document
        self.assertEqual((across["status"], across["resolved_locator"]), ("missing", None))

    def test_own_text_after_an_anchored_table_row_is_found(self):
        text = ('# Top\n\n## Renamed\n\nIntro.\n\n| a | b |\n| - | - |\n| <a id="row-one"></a> x | y |\n\n'
                'Claim sentence after the table.\n')
        connection = self.indexed(text)
        found = self.resolve(connection, "Claim sentence after the table")
        self.assertEqual((found["status"], found["resolved_locator"]), ("resolved", "documents/d.md#top/renamed"))
        row = self.resolve(connection, "x | y")
        self.assertEqual(row["resolved_locator"], "documents/d.md#row-one")

    def test_a_claim_in_a_section_and_in_its_child_or_sibling_is_ambiguous(self):
        connection = self.indexed("# Top\n\nShared claim words.\n\n## Child\n\nShared claim words.\n")
        self.assertEqual(self.resolve(connection, "Shared claim words")["status"], "missing")
        connection = self.indexed("# Top\n\n## A\n\nShared claim words.\n\n## B\n\nShared claim words.\n", "e.md")
        self.assertEqual(resolution.resolve(connection, "documents/e.md#gone", claim="Shared claim words",
                                            root=self.root)["status"], "missing")

    def test_a_claim_only_in_a_child_is_the_childs_not_the_parents(self):
        connection = self.indexed("# Top\n\nParent words.\n\n## Child\n\nOnly the child says this.\n")
        found = self.resolve(connection, "Only the child says this")
        self.assertEqual(found["resolved_locator"], "documents/d.md#top/child")


class RenditionRows(unittest.TestCase):
    """Carbon 3: a rendition's records are one physical line each and its heading spans group them; a claim
    that crosses lines is held by the span alone, a one-line claim by its record, never by both."""

    def connection(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        db.execute("CREATE TABLE sections (id INTEGER PRIMARY KEY, path TEXT, locator TEXT, kind TEXT, "
                   "parent_id INTEGER, line_start INTEGER, line_end INTEGER, text TEXT, lead_text TEXT)")
        rows = [("r.json", "r.json#line-1", "extraction-record", 1, 1, "alpha beta\n"),
                ("r.json", "r.json#line-2", "extraction-record", 2, 2, "gamma delta\n"),
                ("r.json", "r.json#line-3", "extraction-record", 3, 3, "gamma delta\n"),
                ("r.json", "r.json#heading-1", "rendition-heading", 1, 2, "alpha beta\ngamma delta\n"),
                ("r.json", "r.json#heading-3", "rendition-heading", 3, 3, "gamma delta\n")]
        db.executemany("INSERT INTO sections (path,locator,kind,line_start,line_end,text,lead_text) "
                       "VALUES (?,?,?,?,?,?,?)", [(*row, row[-1]) for row in rows])
        return db

    def test_a_multiline_claim_is_held_by_the_span_and_a_one_line_claim_by_its_record(self):
        db = self.connection()
        self.assertEqual(resolution.by_quote(db, "r.json", "alpha beta gamma delta")["locator"], "r.json#heading-1")
        self.assertEqual(resolution.by_quote(db, "r.json", "alpha beta")["locator"], "r.json#line-1")

    def test_a_claim_in_two_records_or_across_spans_is_not_guessed(self):
        db = self.connection()
        self.assertIsNone(resolution.by_quote(db, "r.json", "gamma delta"))
        self.assertIsNone(resolution.by_quote(db, "r.json", "gamma delta gamma delta"))


class ContentHashEqualsDocbanks(Indexed):
    """Carbon 4: an anchor line before a heading is not part of the section docbank hashes."""

    TEXT = ('# Top\n\n<a id="old-name"></a>\n\n## Renamed\n\nBody of renamed.\n\n<a id="tight"></a>\n## Tight\n\n'
            'Tight body.\n')

    def test_the_hash_ignores_anchor_lines_before_the_heading_and_includes_those_before_the_next(self):
        connection = self.indexed(self.TEXT)
        expected = {section["anchor_id"]: section["content_sha256"] for section in anchors.describe(self.TEXT)["sections"]}
        self.assertEqual(len(expected), 4)
        for anchor, digest in expected.items():
            with self.subTest(anchor=anchor):
                found = resolution.resolve(connection, "documents/d.md" + ("#" + anchor if anchor else ""),
                                           root=self.root)
                self.assertEqual((found["status"], found["content_sha256"]), ("resolved", digest))
                pinned = resolution.resolve(connection, found["resolved_locator"],
                                            expected_content_sha256=digest, root=self.root)
                self.assertEqual(pinned["status"], "resolved")

    def test_the_hash_of_the_same_section_with_other_text_is_stale(self):
        connection = self.indexed(self.TEXT.replace("Body of renamed.", "Edited body."))
        digest = {section["anchor_id"]: section["content_sha256"]
                  for section in anchors.describe(self.TEXT)["sections"]}["top/renamed"]
        found = resolution.resolve(connection, "documents/d.md#top/renamed", expected_content_sha256=digest,
                                   root=self.root)
        self.assertEqual(found["status"], "stale")


class PinnedGoldmarkCases(unittest.TestCase):
    """Carbon 5: block rules the golden fixture does not reach, checked against the sections docbank's grammar
    (its Goldmark section parser) finds at the pinned commit."""

    def test_the_cases_were_derived_at_the_pinned_commit(self):
        self.assertEqual(json.loads((CASES / "expected.json").read_text())["docbank_commit"],
                         fixture.PINNED_COMMIT)

    def test_every_case_gives_docbanks_anchors_hashes_and_line_spans(self):
        cases = json.loads((CASES / "expected.json").read_text())["cases"]
        self.assertGreaterEqual(len(cases), 36)
        self.assertEqual({path.stem for path in CASES.glob("*.md")}, set(cases))
        for name, sections in sorted(cases.items()):
            with self.subTest(case=name):
                found = anchors.describe((CASES / f"{name}.md").read_text(encoding="utf-8"))["sections"]
                self.assertEqual([{key: section.get(key) for key in KEYS} for section in found],
                                 [{key: section.get(key) for key in KEYS} for section in sections])


if __name__ == "__main__":
    unittest.main()
