"""Markdown preambles are indexed so ``page-<n>`` and ``line-<n>`` citations resolve (Kata a2kx).

Synthetic paged, headingless, empty and multi-heading documents are read through search, get and citation
resolution. ``tests/preamble_eval.py`` prints the before/after report; ``preamble_eval_before.json`` is its run on
the commit before preamble indexing and ``preamble_eval_after.json`` the committed result of this change."""
from contextlib import closing
import json
from pathlib import Path

from tests import preamble_eval
from tests.docbank_anchor_fixture import cases
from tests.support import WorkspaceCase
from tools.context_index import context_index as index, packets, resolution

HERE = Path(__file__).parent
FIXTURE = {name: text for name, text, _ in cases()}


class Indexed(WorkspaceCase):
    def indexed(self, **documents):
        (self.root / "documents").mkdir(exist_ok=True)
        for name, text in documents.items():
            (self.root / "documents" / f"{name}.md").write_text(text)
        self.config["documents"] = [{"path": f"documents/{name}.md", "role": "toolkit-documentation", "context": []}
                                    for name in documents]
        self.build()
        connection = index.readonly(self.db)
        self.addCleanup(connection.close)
        return connection

    def resolve(self, connection, name, anchor, **pins):
        return resolution.resolve(connection, f"documents/{name}.md#{anchor}", root=self.root, **pins)

    def get(self, connection, name, anchor):
        return packets.packet(connection, index.load_manifest(self.manifest, self.root)[0],
                              f"documents/{name}.md#{anchor}", 30000, root=self.root)

    def search(self, connection, query, path=None):
        return [hit["locator"] for hit in index.search(connection, query, 20, path, root=self.root)["hits"]]


class PreambleCitationsResolve(Indexed):
    def test_a_headingless_document_resolves_each_cited_line_to_exactly_that_line(self):
        connection = self.indexed(plain=FIXTURE["headingless"])
        for number, text in ((1, "no headings here"), (2, "just lines")):
            with self.subTest(line=number):
                found = self.resolve(connection, "plain", f"line-{number}")
                self.assertEqual((found["status"], found["tier"], found["resolved_anchor"]),
                                 ("resolved", "anchor", f"line-{number}"))
                piece, = self.get(connection, "plain", f"line-{number}")["pieces"]
                self.assertEqual((piece["text"].strip(), piece["line_start"], piece["line_end"]), (text, number, number))

    def test_a_multi_heading_preamble_cites_its_lines_and_leaves_the_heading_targets_alone(self):
        connection = self.indexed(multi=preamble_eval.MULTI)
        self.assertEqual(self.resolve(connection, "multi", "line-2")["resolved_locator"], "documents/multi.md#line-2")
        self.assertEqual(self.resolve(connection, "multi", "line-3")["status"], "missing")  # a blank line
        piece, = self.get(connection, "multi", "line-2")["pieces"]
        self.assertTrue(piece["text"].startswith("Overview line two"))
        self.assertNotIn("Guide body", piece["text"])  # not the heading that follows, not the whole document
        guide = self.get(connection, "multi", "guide")["pieces"]
        self.assertIn("Overview line one", "".join(p["text"] for p in guide))  # the introduction still rides along
        for anchor in ("guide", "guide/notes", "guide/notes-2", "notes-2"):
            self.assertEqual(self.resolve(connection, "multi", anchor)["status"], "resolved")

    def test_a_paged_rendition_preamble_is_cited_by_page_and_a_page_is_one_section(self):
        connection = self.indexed(paged=FIXTURE["paged-headingless"], cover=FIXTURE["paged-preamble"])
        for anchor, text in (("page-1", "First page has plain text only"), ("page-2", "Second page is plain too"),
                             ("page-3", "Third page ends the file")):
            with self.subTest(anchor=anchor):
                found = self.resolve(connection, "paged", anchor)
                self.assertEqual((found["status"], found["resolved_anchor"]), ("resolved", anchor))
                self.assertIn(text, "".join(p["text"] for p in self.get(connection, "paged", anchor)["pieces"]))
        self.assertEqual(self.resolve(connection, "paged", "line-1")["status"], "missing")  # the page names it
        self.assertEqual(self.resolve(connection, "cover", "page-1")["status"], "resolved")
        self.assertEqual(self.resolve(connection, "cover", "chapter")["status"], "resolved")

    def test_every_golden_fallback_anchor_resolves_in_the_local_index(self):
        for name, text, expected in cases():
            if not expected["fallback_anchors"]:
                continue
            with self.subTest(case=name):
                connection = self.indexed(**{name.replace("-", ""): text})
                for item in expected["fallback_anchors"]:
                    found = self.resolve(connection, name.replace("-", ""), item["anchor_id"])
                    self.assertEqual(found["status"], "resolved")

    def test_empty_blank_and_heading_first_documents_have_no_preamble_to_cite(self):
        connection = self.indexed(empty="", blank="\n  \n\n", headed=preamble_eval.HEADED)
        for name, anchor in (("empty", "line-1"), ("empty", "page-1"), ("blank", "line-2"), ("headed", "line-1")):
            with self.subTest(name=name, anchor=anchor):
                self.assertEqual(self.resolve(connection, name, anchor)["status"], "missing")
                with self.assertRaisesRegex(index.IndexError_, "not indexed"):
                    self.get(connection, name, anchor)
        self.assertEqual(self.resolve(connection, "headed", "only-headings")["status"], "resolved")

    def test_a_missing_or_wrong_target_is_refused_not_guessed(self):
        connection = self.indexed(multi=preamble_eval.MULTI)
        for anchor in ("line-9", "page-1", "line-0", "line-"):
            with self.subTest(anchor=anchor):
                self.assertEqual(self.resolve(connection, "multi", anchor)["status"], "missing")
                with self.assertRaisesRegex(index.IndexError_, "not indexed"):
                    self.get(connection, "multi", anchor)

    def test_a_preamble_citation_pinned_to_old_text_is_stale_and_returns_no_text(self):
        old = self.indexed(multi=preamble_eval.MULTI)
        pinned = self.resolve(old, "multi", "line-1")["content_sha256"]
        old_source = old.execute("SELECT hash FROM documents").fetchone()[0]
        edited = preamble_eval.MULTI.replace("quarterly zebra planning", "yearly zebra planning")
        current = self.indexed(multi=edited)
        found = self.resolve(current, "multi", "line-1", expected_content_sha256=pinned)
        self.assertEqual((found["status"], "content_sha256" in found), ("stale", False))
        self.assertNotEqual(found["current_content_sha256"], pinned)
        self.assertEqual(self.resolve(current, "multi", "line-2", expected_content_sha256=
                                      self.resolve(old, "multi", "line-2")["content_sha256"])["status"], "resolved")
        pin = packets.packet(current, index.load_manifest(self.manifest, self.root)[0], "documents/multi.md#line-1",
                             30000, root=self.root, expected_source_hash=old_source)
        self.assertEqual(pin["status"], "stale")
        self.assertNotIn("pieces", pin)

    def test_a_heading_that_already_owns_a_line_name_keeps_it(self):
        connection = self.indexed(odd="Preamble text.\n\n# Line 1\n\nHeading body.\n")
        found = self.resolve(connection, "odd", "line-1")
        self.assertEqual(found["resolved_locator"], "documents/odd.md#line-1")
        self.assertIn("Heading body", self.get(connection, "odd", "line-1")["pieces"][0]["text"])

    def test_an_anchored_entry_before_the_first_heading_keeps_its_own_text(self):
        text = 'Intro line.\n\n<a id="first-entry"></a>\nEntry text.\n\n# Later\n\nBody.\n'
        connection = self.indexed(entry=text)
        self.assertEqual(self.resolve(connection, "entry", "line-1")["status"], "resolved")
        self.assertEqual(self.resolve(connection, "entry", "line-4")["status"], "missing")
        self.assertIn("Entry text", self.get(connection, "entry", "first-entry")["pieces"][0]["text"])

    def test_unanchored_text_after_an_anchored_row_before_the_first_heading_is_still_cited(self):
        """Roborev 1915: only lines an entry or row owns stay with it; the plain line after it is a preamble line."""
        text = '| a | b |\n| - | - |\n| <a id="row-one"></a> x | y |\n\nPlain line after the table.\n\n# Later\n\nBody.\n'
        connection = self.indexed(rows=text)
        found = self.resolve(connection, "rows", "line-5")
        self.assertEqual((found["status"], found["resolved_locator"]), ("resolved", "documents/rows.md#line-5"))
        piece, = self.get(connection, "rows", "line-5")["pieces"]
        self.assertEqual(piece["text"].strip(), "Plain line after the table.")
        self.assertEqual(self.resolve(connection, "rows", "line-3")["status"], "missing")  # the row's own line
        self.assertIn("x | y", self.get(connection, "rows", "row-one")["pieces"][0]["text"])
        quoted = resolution.resolve(connection, "documents/rows.md#gone", claim="Plain line after", root=self.root)
        self.assertEqual(quoted["resolved_locator"], "documents/rows.md#line-5")

    def test_a_preamble_read_carries_the_context_rules_attached_to_its_document(self):
        """Roborev 1915: a heading inherits the document locator's context rules through its parent; so does a
        preamble line, without the document introduction being repeated in it."""
        (self.root / "documents").mkdir(exist_ok=True)
        (self.root / "documents/d.md").write_text("Intro line.\n\n# Head\n\nBody.\n")
        (self.root / "documents/rule.md").write_text("# Companion\n\nRequired companion text.\n")
        self.config["documents"] = [{"path": f"documents/{name}.md", "role": "toolkit-documentation", "context": []}
                                    for name in ("d", "rule")]
        self.config["context_rules"] = {"documents/d.md": ["documents/rule.md"]}
        self.build()
        connection = index.readonly(self.db)
        self.addCleanup(connection.close)
        for anchor in ("head", "line-1"):
            with self.subTest(anchor=anchor):
                pieces = self.get(connection, "d", anchor)["pieces"]
                self.assertIn("Required companion text", "".join(piece["text"] for piece in pieces))
        self.assertEqual(sum("Intro line" in p["text"] for p in self.get(connection, "d", "line-1")["pieces"]), 1)


class PreambleSearch(Indexed):
    def test_a_hit_in_a_preamble_names_its_line_and_the_document_is_not_listed_twice(self):
        connection = self.indexed(multi=preamble_eval.MULTI)
        self.assertEqual(self.search(connection, "zebra planning"), ["documents/multi.md#line-1"])
        hit, = index.search(connection, "zebra planning", 5, None, root=self.root)["hits"]
        self.assertEqual((hit["line_start"], hit["line_end"]), (1, 1))
        found = self.search(connection, "planning")
        self.assertEqual(len(found), len(set(found)))
        self.assertNotIn("documents/multi.md", found)
        self.assertIn("documents/multi.md#guide", found)

    def test_terms_spread_over_several_lines_still_find_the_document(self):
        connection = self.indexed(plain=FIXTURE["headingless"])
        self.assertEqual(self.search(connection, "headings lines"), ["documents/plain.md"])
        self.assertEqual(self.search(connection, "headings"), ["documents/plain.md#line-1"])

    def test_a_page_hit_names_the_page(self):
        connection = self.indexed(paged=FIXTURE["paged-headingless"])
        self.assertEqual(self.search(connection, "third page ends"), ["documents/paged.md#page-3"])

    def test_a_search_scoped_to_one_document_and_absence_reports_still_work(self):
        connection = self.indexed(multi=preamble_eval.MULTI, other=preamble_eval.HEADED)
        self.assertEqual(self.search(connection, "zebra", "documents/other.md"), ["documents/other.md#only-headings"])
        result = index.search(connection, "zzqqxx", 5, None, root=self.root)
        self.assertEqual((result["hits"], result["absence"]["classification"]), ([], "absent-corpus"))


class BeforeAndAfterEval(WorkspaceCase):
    @classmethod
    def load(cls, name):
        return json.loads((HERE / name).read_text())

    def test_the_committed_after_report_is_what_the_current_code_gives(self):
        self.assertEqual(preamble_eval.report(), self.load("preamble_eval_after.json"))

    def test_only_preamble_citations_changed_and_every_heading_and_document_target_is_unchanged(self):
        before, after = self.load("preamble_eval_before.json"), self.load("preamble_eval_after.json")
        changed = {locator for locator in after["citations"] if after["citations"][locator] != before["citations"][locator]}
        self.assertTrue(changed)
        for locator in changed:
            with self.subTest(locator=locator):
                self.assertRegex(locator, r"#(page|line)-\d+$")
                self.assertEqual(before["citations"][locator]["resolve"]["status"], "missing")
                self.assertEqual(after["citations"][locator]["resolve"]["status"], "resolved")
        for locator in set(after["citations"]) - changed:
            self.assertIn(after["citations"][locator]["resolve"]["status"], ("resolved", "missing"))
        for heading in ("documents/multi.md#guide", "documents/multi.md#guide/notes-2", "documents/paged.md#chapter",
                        "documents/headed.md#only-headings", "documents/multi.md"):
            self.assertEqual(after["citations"][heading], before["citations"][heading])
