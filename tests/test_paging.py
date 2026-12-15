"""Section outline and complete-section paging for get (Kata rv07). Every document is synthetic."""

from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json

from tools.context_index import context_index as index
from tools.context_index import packets
from tools.review_events import corrections
from tools.review_events import event_store as events

from tests.support import WorkspaceCase

PATH = "documents/guide.md"
CLAIM = "The relay keeps a ledger of every handoff"
SECTIONS = ("Setup", "Operation", "Teardown")


def body(label, count):
    return "".join(f"{label} line {number:03d} describes the {label.lower()} routine in detail.\n"
                   for number in range(1, count + 1))


def guide():
    return ("# Guide\n\nIntroduction to the relay.\n\n"
            "## Setup\n\n" + body("Setup", 40) + "\n### Setup checks\n\n" + body("Check", 5) + "\n"
            "## Operation\n\n" + body("Operation", 30) + f"{CLAIM} for later audit.\n\n"
            "## Teardown\n\nSee [the ledger][ledger] for the handoff record.\n\n" + body("Teardown", 10) +
            "\n## Appendix\n\n[ledger]: https://example.invalid/ledger\n")


class PagingCase(WorkspaceCase):
    def setUp(self):
        super().setUp()
        (self.root / "documents").mkdir()
        (self.root / PATH).write_text(guide())
        self.config["documents"] = [{"path": PATH, "role": "guide", "context": []}]
        self.build()

    def cli(self, *operation):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = index.main(["--root", str(self.root), "--manifest", str(self.manifest),
                               "--db", str(self.db), *operation])
        return code, stdout.getvalue(), stderr.getvalue()

    def get(self, locator, max_chars=60000, **options):
        with closing(index.readonly(self.db)) as connection:
            return packets.packet(connection, self.config, locator, max_chars, root=self.root, **options)

    def outline(self, locator):
        with closing(index.readonly(self.db)) as connection:
            return packets.outline(connection, locator, root=self.root)

    def pages(self, locator, max_chars):
        offset, result = 0, []
        while offset is not None:
            page = self.get(locator, max_chars, offset=offset)
            result.append(page)
            offset = page["page"]["next_offset"]
        return result


class Outline(PagingCase):
    def test_document_outline_lists_headings_with_locators_depths_and_sizes(self):
        result = self.outline(PATH)
        self.assertEqual((result["command"], result["path"], result["requested_locator"]),
                         ("outline", PATH, PATH))
        titles = [(item["title"], item["depth"]) for item in result["sections"]]
        self.assertEqual(titles, [(PATH, 0), ("Guide", 1), ("Setup", 2), ("Setup checks", 3),
                                  ("Operation", 2), ("Teardown", 2),
                                  ("Appendix", 2)])
        self.assertEqual(result["section_count"], 7)
        by_title = {item["title"]: item for item in result["sections"]}
        with closing(index.readonly(self.db)) as connection:
            for item in result["sections"]:
                row = index.get_section(connection, item["locator"], self.root)
                self.assertEqual((item["characters"], item["own_characters"]),
                                 (len(row["text"]), len(row["lead_text"])))
                self.assertEqual((item["line_start"], item["line_end"]), (row["line_start"], row["line_end"]))
        self.assertEqual(by_title["Setup checks"]["parent_locator"], by_title["Setup"]["locator"])
        self.assertIsNone(by_title[PATH]["parent_locator"])
        self.assertEqual(by_title[PATH]["characters"], len((self.root / PATH).read_text()))
        self.assertGreater(by_title["Setup"]["characters"], by_title["Setup"]["own_characters"])
        self.assertEqual(result["source_hash"], self.get(PATH)["pieces"][0]["source_hash"])

    def test_section_outline_covers_only_that_subtree(self):
        setup = next(item for item in self.outline(PATH)["sections"] if item["title"] == "Setup")
        result = self.outline(setup["locator"])
        self.assertEqual([(item["title"], item["depth"]) for item in result["sections"]],
                         [("Setup", 0), ("Setup checks", 1)])

    def test_every_outline_locator_resolves_with_get(self):
        for item in self.outline(PATH)["sections"]:
            with self.subTest(locator=item["locator"]):
                piece = next(p for p in self.get(item["locator"])["pieces"] if "selected-section" in p["reasons"])
                self.assertEqual(len(piece["text"]), item["characters"])

    def test_cli_outline_is_compact_json_and_refuses_an_unindexed_locator(self):
        code, out, err = self.cli("outline", PATH)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["section_count"], 7)
        self.assertEqual(self.cli("outline", PATH + "#nowhere")[0], 1)

    def test_outline_budget_refuses_without_truncating(self):
        code, out, err = self.cli("outline", PATH, "--max-output-chars=200")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Complete serialized output requires", err)

    def test_documents_without_headings_have_an_empty_outline(self):
        (self.root / "documents/flat.md").write_text("Just a flat note.\n")
        self.config["documents"].append({"path": "documents/flat.md", "role": "guide", "context": []})
        self.build()
        result = self.outline("documents/flat.md")
        self.assertEqual([item["title"] for item in result["sections"]], ["documents/flat.md"])
        self.assertEqual(result["sections"][0]["depth"], 0)


class Paging(PagingCase):
    def selected_text(self, page):
        return "".join(p["text"] for p in page["pieces"] if "selected-section" in p["reasons"])

    def test_pages_reassemble_the_section_exactly(self):
        locator = PATH + "#setup"
        whole = self.get(locator)
        expected = "".join(p["text"] for p in whole["pieces"] if "selected-section" in p["reasons"])
        pages = self.pages(locator, 1000)
        self.assertGreater(len(pages), 2)
        self.assertEqual("".join(self.selected_text(page) for page in pages), expected)
        self.assertEqual([page["page"]["complete"] for page in pages], [False] * (len(pages) - 1) + [True])
        self.assertIsNone(pages[-1]["page"]["next_offset"])
        self.assertEqual({page["page"]["total_characters"] for page in pages}, {len(expected)})
        offsets = [page["page"]["offset"] for page in pages]
        self.assertEqual(offsets[0], 0)
        self.assertEqual(offsets[1:], [page["page"]["next_offset"] for page in pages[:-1]])
        for page in pages:
            self.assertLessEqual(page["characters"], 1000)
            for piece in page["pieces"]:
                if "selected-section" in piece["reasons"]:
                    lines = (self.root / piece["path"]).read_text().splitlines(keepends=True)
                    self.assertEqual(piece["text"], "".join(lines[piece["line_start"] - 1:piece["line_end"]]))

    def test_a_section_that_fits_is_one_complete_page(self):
        page = self.get(PATH + "#teardown", offset=0)
        self.assertEqual((page["page"]["complete"], page["page"]["next_offset"]), (True, None))
        self.assertEqual(self.selected_text(page),
                         "".join(p["text"] for p in self.get(PATH + "#teardown")["pieces"]
                                 if "selected-section" in p["reasons"]))

    def test_omitting_offset_leaves_the_read_unchanged(self):
        self.assertNotIn("page", self.get(PATH + "#setup"))
        with self.assertRaisesRegex(index.IndexError_, "Complete packet requires"):
            self.get(PATH + "#setup", 1500)

    def test_context_travels_with_every_page(self):
        pages = self.pages(PATH + "#setup-checks", 2400)
        self.assertGreater(len(pages), 1)
        for page in pages:
            reasons = {reason for piece in page["pieces"] for reason in piece["reasons"]}
            self.assertIn("ancestor-lead-in", reasons)
            self.assertIn("document-introduction", reasons)
            self.assertEqual(page["characters"], page["page"]["characters"] + page["page"]["context_characters"])

    def test_pages_carry_only_the_reference_definitions_their_text_needs(self):
        pages = self.pages(PATH + "#teardown", 700)
        flagged = [page for page in pages if any("reference-link-definition" in p["reasons"]
                                                 for p in page["pieces"])]
        self.assertEqual(len(flagged), 1)
        self.assertIn("[the ledger][ledger]", self.selected_text(flagged[0]))

    def test_offsets_must_be_line_boundaries_inside_the_text(self):
        first = self.get(PATH + "#setup", 1500, offset=0)
        for bad, message in ((first["page"]["next_offset"] + 1, "line boundary"), (10 ** 9, "beyond"),
                             (-1, "non-negative")):
            with self.subTest(offset=bad), self.assertRaisesRegex(index.IndexError_, message):
                self.get(PATH + "#setup", 1500, offset=bad)

    def test_a_budget_too_small_for_context_plus_one_line_is_refused(self):
        with self.assertRaisesRegex(index.IndexError_, "Increase --max-chars to at least"):
            self.get(PATH + "#setup", 40, offset=0)
        code, out, err = self.cli("get", PATH + "#setup", "--max-chars=40", "--offset=0")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("No required context has been truncated", err)

    def test_the_output_budget_still_refuses_a_page_without_truncating(self):
        code, out, err = self.cli("get", PATH + "#setup", "--max-chars=1500", "--offset=0",
                                  "--max-output-chars=500")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Complete serialized output requires", err)

    def test_cli_pages_in_full_and_compact_formats(self):
        for options in ((), ("--format=compact",)):
            offset, text = 0, ""
            while offset is not None:
                code, out, err = self.cli("get", PATH + "#setup", "--max-chars=1500", f"--offset={offset}", *options)
                self.assertEqual(code, 0, err)
                page = json.loads(out)
                text += "".join(p["text"] for p in page["pieces"] if "selected-section" in p["reasons"])
                offset = page["page"]["next_offset"]
            self.assertEqual(text, "".join(p["text"] for p in self.get(PATH + "#setup")["pieces"]
                                           if "selected-section" in p["reasons"]))

    def test_a_pin_from_the_first_page_refuses_a_later_page_of_a_changed_document(self):
        first = self.get(PATH + "#setup", 1500, offset=0)
        seen = first["pieces"][0]["source_hash"]
        followed = self.get(PATH + "#setup", 1500, offset=first["page"]["next_offset"],
                            expected_source_hash=seen)
        self.assertIn("pieces", followed)
        (self.root / PATH).write_text(guide() + "\nA later edit.\n")
        self.build()
        stale = self.get(PATH + "#setup", 1500, offset=first["page"]["next_offset"], expected_source_hash=seen)
        self.assertEqual(stale["status"], "stale")
        self.assertNotIn("pieces", stale)


class PagingCorrections(PagingCase):
    def setUp(self):
        super().setUp()
        events.initialize(self.root)
        corrections.initialize(self.root)
        self.build()
        state = corrections.status(self.root)["state_token"]
        drafts = [{"kind": "dispute", "locator": PATH + "#operation", "claim": CLAIM,
                   "summary": "The audit log says handoffs are not ledgered.",
                   "source": {"type": "question", "question": "Is every handoff ledgered?",
                              "answer": "No.", "answered_by": "records-officer",
                              "answered_on": "2024-05-01"}}]
        self.correction = corrections.append(self.root, drafts, "test-runner", "req-1", state)["correction_ids"][0]

    def test_a_correction_marks_only_the_page_that_carries_its_claim(self):
        pages = self.pages(PATH + "#operation", 1200)
        marked = [page for page in pages if any("corrections" in p for p in page["pieces"])]
        self.assertEqual(len(marked), 1)
        self.assertIn(CLAIM, self.selected(marked[0]))
        piece = next(p for p in marked[0]["pieces"] if "corrections" in p)
        self.assertEqual(piece["corrections"][0]["correction_id"], self.correction)
        self.assertEqual(piece["confidence"]["level"], "low")
        for page in pages:
            if page is not marked[0]:
                self.assertEqual(page["confidence"]["level"], "normal")

    def test_a_claim_split_across_a_page_boundary_marks_every_page_it_touches(self):
        text = (self.root / PATH).read_text()
        (self.root / PATH).write_text(text.replace(
            CLAIM + " for later audit.", "The relay keeps a ledger\nof every handoff for later audit."))
        self.build()
        state = corrections.status(self.root)["state_token"]
        drafts = [{"kind": "dispute", "locator": PATH + "#operation", "claim": CLAIM, "summary": "Split claim.",
                   "source": {"type": "question", "question": "Split?", "answer": "No.",
                              "answered_by": "records-officer", "answered_on": "2024-05-01"}}]
        corrections.append(self.root, drafts, "test-runner", "req-2", state)
        # Find a budget that cuts the claim's two lines onto different pages.
        for budget in range(700, 1500, 7):
            pages = self.pages(PATH + "#operation", budget)
            texts = [self.selected(page) for page in pages]
            if all(CLAIM not in text for text in texts) and any("relay keeps a ledger" in t for t in texts):
                marked = [page for page in pages if any("corrections" in p for p in page["pieces"])]
                self.assertEqual(len(marked), 2)
                return
        self.fail("no budget split the claim across pages")

    def selected(self, page):
        return "".join(p["text"] for p in page["pieces"] if "selected-section" in p["reasons"])



class PagingReviewFixes(PagingCase):
    def test_a_longer_excerpt_equal_to_required_context_fits_where_one_line_does_not(self):
        # The title section's first four lines are also the document introduction: a page of them adds
        # no context of its own (the same piece), so it fits a budget the one-line page does not.
        intro = "# Dup\n\nShared opening line of the note.\n\n"
        (self.root / "documents/dup.md").write_text(intro + "## Part\n\nBody line of the part.\n")
        self.config["documents"].append({"path": "documents/dup.md", "role": "guide", "context": []})
        self.build()
        locator = "documents/dup.md#dup"
        self.assertEqual(self.get(locator, 10 ** 6, offset=0)["page"]["complete"], True)
        budget = len(intro)
        with self.assertRaisesRegex(index.IndexError_, "Increase --max-chars"):
            self.get(locator, budget - 1, offset=0)
        page = self.get(locator, budget, offset=0)
        self.assertEqual((page["characters"], page["page"]["next_offset"]), (budget, budget))
        self.assertFalse(page["page"]["complete"])
        self.assertEqual([p["reasons"] for p in page["pieces"]],
                         [["selected-section", "document-introduction"]])

    def test_outline_lists_a_heading_nested_under_an_anchored_entry(self):
        (self.root / "documents/anchored.md").write_text(
            "# Top\n\n<a id=\"note\"></a>\nAn anchored note.\n\n### Deep heading\n\nDeep text.\n")
        self.config["documents"].append({"path": "documents/anchored.md", "role": "guide", "context": []})
        self.build()
        for locator in ("documents/anchored.md", "documents/anchored.md#top"):
            titles = [item["title"] for item in self.outline(locator)["sections"]]
            self.assertIn("Deep heading", titles, locator)
        deep = next(item for item in self.outline("documents/anchored.md")["sections"]
                    if item["title"] == "Deep heading")
        self.get(deep["locator"])

    def test_a_drifted_correction_marks_every_page_of_its_section(self):
        events.initialize(self.root)
        corrections.initialize(self.root)
        self.build()
        state = corrections.status(self.root)["state_token"]
        claim = "Setup line 003 describes the setup routine in detail."
        drafts = [{"kind": "dispute", "locator": PATH + "#setup", "claim": claim, "summary": "Disputed.",
                   "source": {"type": "question", "question": "q", "answer": "a",
                              "answered_by": "records-officer", "answered_on": "2024-05-01"}}]
        corrections.append(self.root, drafts, "test-runner", "req-d", state)
        # The claim leaves its subsection but survives, verbatim, in a later one.
        text = (self.root / PATH).read_text().replace(claim, "Setup line 003 was reworded entirely.\n")
        (self.root / PATH).write_text(text.replace("Teardown line 001", claim.rstrip(".") + ". Teardown line 001"))
        self.build()
        # Paging the whole document must not place the drifted correction at the unrelated copy only.
        pages = self.pages(PATH, 1500)
        self.assertGreater(len(pages), 2)
        for page in pages:
            self.assertTrue(any("corrections" in p for p in page["pieces"]), page["page"])

    def test_a_compact_paged_full_request_repeats_the_offset(self):
        first = self.get(PATH + "#setup", 1000, offset=0)
        second = self.get(PATH + "#setup", 1000, offset=first["page"]["next_offset"])
        request = packets.compact_packet(second)["navigation"]["full_request"]
        self.assertEqual(request["offset"], second["page"]["offset"])
        self.assertEqual(request["locator"], PATH + "#setup")
        self.assertNotIn("offset", packets.compact_packet(self.get(PATH + "#teardown"))["navigation"]["full_request"])
