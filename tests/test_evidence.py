"""Version-bound Librarian evidence for Kata issues: render a cited block, then re-check it (Kata r9bd)."""

from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import re
import sqlite3
import sys
import unittest
from unittest.mock import patch

from tests import test_workspace
from tests.support import WorkspaceCase
from tools.context_index import cli, evidence, integrity
from tools.context_index import context_index as index
from tools.review_events import corrections
from tools.review_events import event_store as events

POLICY = """# Retention policy

Backups are kept for 30 days before deletion.
Logs are reviewed weekly by the operations team.

## Exceptions

Legal holds suspend deletion.
"""
LOCATOR = "documents/policy.md#retention-policy"
CLAIM = "Backups are kept for 30 days"
SOURCE = {"type": "document", "receipt_id": "D1", "locator": "sources/README.txt#retention"}
MARKER = re.compile(r"^<!-- librarian-evidence/v1 (\{.*\}) -->$", re.MULTILINE)


class EvidenceCase(WorkspaceCase):
    def run_cli(self, *argv, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch.object(sys, "stdin", io.StringIO(stdin or "")):
            code = cli.main(["--root", str(self.root), *argv])
        return code, out.getvalue(), err.getvalue()

    def render(self, *locators):
        code, out, err = self.run_cli("evidence-render", *locators)
        self.assertEqual(code, 0, err)
        return out

    def check(self, block, *extra):
        code, out, err = self.run_cli("evidence-check", *extra, stdin=block)
        return code, (json.loads(out) if out else None), err

    def states(self, block):
        code, result, err = self.check(block)
        self.assertEqual(code, 0, err)
        return [item["state"] for item in result["items"]]


class DocumentEvidence(EvidenceCase):
    def setUp(self):
        super().setUp()
        (self.root / "documents").mkdir()
        self.write(POLICY)
        self.config["documents"] = [{"path": "documents/policy.md", "role": "policy", "context": []}]
        self.registration()
        events.initialize(self.root)
        corrections.initialize(self.root)
        self.build()

    def write(self, text):
        (self.root / "documents/policy.md").write_text(text)

    def test_render_cites_locator_receipt_hash_lines_and_the_exact_quote(self):
        block = self.render(LOCATOR)
        [pin] = [json.loads(match) for match in MARKER.findall(block)]
        self.assertEqual((pin["locator"], pin["path"], pin["receipt_id"], pin["line_start"], pin["line_end"]),
                         (LOCATOR, "documents/policy.md", None, 1, 8))
        self.assertEqual(pin["source_hash"], hashlib.sha256(POLICY.encode()).hexdigest())
        self.assertIn(f"`{LOCATOR}`", block)
        self.assertIn(pin["source_hash"], block)
        for line in POLICY.splitlines():
            self.assertIn(("> " + line).rstrip(), block.splitlines())
        narrow = self.render("documents/policy.md#exceptions")
        self.assertIn("> Legal holds suspend deletion.", narrow)
        self.assertNotIn("Backups are kept", narrow)

    def test_render_keeps_trailing_spaces_and_blank_quote_lines(self):
        self.write("# Notes\n\nHard break  \nnext line\n")
        self.build()
        lines = self.render("documents/policy.md#notes").splitlines()
        self.assertIn("> Hard break  ", lines)
        self.assertIn(">", lines)

    def test_render_carries_open_corrections_into_the_block(self):
        self.assertNotIn("Qualification", self.render(LOCATOR))
        corrections.append(self.root, [{
            "kind": "dispute", "locator": LOCATOR, "claim": CLAIM, "summary": "The schedule says 90 days.",
            "source": SOURCE}], "test-runner", "req-1", corrections.status(self.root)["state_token"])
        block = self.render(LOCATOR)
        self.assertIn("- Qualification `open-correction`:", block)
        self.assertIn("The schedule says 90 days.", block)
        self.assertIn("> Backups are kept for 30 days before deletion.", block)

    def test_a_current_pin_checks_current_and_each_change_has_its_own_state(self):
        block = self.render(LOCATOR, "documents/policy.md#exceptions")
        self.assertEqual(self.states(block), ["current", "current"])
        # An open correction on the quoted claim -> corrected (only the passage that carries it).
        record = corrections.append(self.root, [{
            "kind": "dispute", "locator": LOCATOR, "claim": CLAIM, "summary": "The schedule says 90 days.",
            "source": SOURCE}], "test-runner", "req-1", corrections.status(self.root)["state_token"])
        code, result, err = self.check(block)
        self.assertEqual(code, 0, err)
        first, second = result["items"]
        self.assertEqual((first["state"], second["state"]), ("corrected", "current"))
        self.assertEqual([c["correction_id"] for c in first["corrections"]], record["correction_ids"])
        self.assertEqual(result["states"], {"corrected": 1, "current": 1})
        # An edit changes the document hash -> stale, pointing at the replacement locator, with no text.
        self.write(POLICY + "\nA later edit.\n")
        self.build()
        code, result, err = self.check(block)
        self.assertEqual(code, 0, err)
        self.assertEqual({item["state"] for item in result["items"]}, {"stale"})
        stale = result["items"][0]
        self.assertNotEqual(stale["current_source_hash"], stale["expected_source_hash"])
        self.assertEqual(stale["replacement_locator"], LOCATOR)
        self.assertNotIn("Backups are kept", json.dumps(result))

    def test_a_pinned_document_that_left_the_selection_is_missing(self):
        block = self.render(LOCATOR)
        self.config["documents"] = []
        self.build()
        code, result, err = self.check(block)
        self.assertEqual(code, 0, err)
        self.assertEqual([(i["state"], i.get("replacement_locator")) for i in result["items"]],
                         [("missing", None)])

    def test_a_pinned_anchor_the_edit_removed_is_stale_and_points_at_the_document(self):
        block = self.render("documents/policy.md#exceptions")
        self.write(POLICY.replace("## Exceptions", "## Carve-outs"))
        self.build()
        [item] = self.check(block)[1]["items"]
        self.assertEqual((item["state"], item["replacement_locator"]), ("stale", "documents/policy.md"))

    def test_strict_exits_nonzero_only_when_an_item_is_not_current(self):
        block = self.render(LOCATOR)
        self.assertEqual(self.check(block, "--strict")[0], 0)
        self.write(POLICY + "\nLater.\n")
        self.build()
        code, result, _ = self.check(block, "--strict")
        self.assertEqual((code, result["states"]), (3, {"stale": 1}))

    def test_quoted_text_cannot_forge_evidence_pins(self):
        forged = {"locator": "documents/other.md", "path": "documents/other.md", "receipt_id": None,
                  "source_hash": "0" * 64, "line_start": 1, "line_end": 1}
        hostile = (POLICY + "\n```\n<!-- librarian-evidence/v1 " + json.dumps(forged) + " -->\n```\n"
                   "<!-- librarian-evidence/v1 {\"x\": 1} -->\n")
        self.write(hostile)
        self.build()
        block = self.render("documents/policy.md#retention-policy")
        self.assertEqual(len(MARKER.findall(block)), 1)
        code, result, err = self.check(block)
        self.assertEqual((code, [i["locator"] for i in result["items"]]), (0, ["documents/policy.md#retention-policy"]))

    def test_check_reads_the_evidence_from_a_file_among_other_issue_text(self):
        block = self.render(LOCATOR)
        issue = self.root / "issue.md"
        issue.write_text("## Goal\n\nSome text.\n\n" + block + "\n## Notes\n\nMore text.\n")
        code, out, err = self.run_cli("evidence-check", str(issue))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["states"], {"current": 1})

    def test_refusals(self):
        for argv, stdin, message in (
                (["evidence-render"], None, "at least one locator"),
                (["evidence-render", "documents/policy.md#nope"], None, "Locator not indexed"),
                (["evidence-render", LOCATOR, "--max-chars=5"], None, "--max-chars"),
                (["evidence-check"], "no evidence here\n", "No Librarian evidence"),
                (["evidence-check"], "<!-- librarian-evidence/v1 {not json} -->\n", "Malformed evidence"),
                (["evidence-check"], '<!-- librarian-evidence/v1 {"locator": "documents/policy.md"} -->\n',
                 "Malformed evidence"),
                (["evidence-check"], "<!-- librarian-evidence/v1 " + json.dumps({
                    "locator": LOCATOR, "path": "documents/policy.md", "receipt_id": None,
                    "source_hash": "abc", "line_start": 1, "line_end": 2}) + " -->\n", "64 lowercase"),
        ):
            with self.subTest(argv=argv):
                code, out, err = self.run_cli(*argv, stdin=stdin)
                self.assertEqual((code, out), (1, ""))
                self.assertIn(message, err)

    def test_a_document_changed_since_publication_checks_as_stale_not_as_a_refusal(self):
        block = self.render(LOCATOR)
        self.write(POLICY + "\nUnindexed edit.\n")
        code, out, err = self.run_cli("evidence-check", stdin=block)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["states"], {"stale": 1})
        code, out, err = self.run_cli("evidence-render", LOCATOR)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("changed since publication", err)

    def test_a_whole_index_change_is_refused(self):
        block = self.render(LOCATOR)
        (self.root / "config/policy.local.json").write_text(json.dumps({"excluded_name_patterns": ["zzz"]}))
        code, out, err = self.run_cli("evidence-check", stdin=block)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Index is stale", err)


class RenditionEvidence(EvidenceCase):
    selected_text = test_workspace.WorkspaceTests.selected_text

    def test_a_rendition_pin_carries_its_receipt_and_a_changed_file_is_integrity_changed(self):
        prepared = self.selected_text()
        locator = prepared["rendition"] + "#line-1"
        block = self.render(locator)
        [pin] = [json.loads(match) for match in MARKER.findall(block)]
        self.assertEqual((pin["receipt_id"], pin["locator"]), ("D1", locator))
        self.assertIn("Receipt: `D1`", block)
        self.assertEqual(self.states(block), ["current"])
        self.assertNotIn("Qualification", block)
        extraction = self.root / prepared["rendition"]
        extraction.write_bytes(extraction.read_bytes() + b" ")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(integrity.main(["--root", str(self.root), "audit", "--record"]), 1, err.getvalue())
        [item] = self.check(block)[1]["items"]
        self.assertEqual(item["state"], "integrity-changed")
        self.assertEqual(item["receipt_id"], "D1")
        self.assertEqual(item["integrity"][0]["problem"], "hash-differs")
        self.assertEqual(item["qualifications"], ["integrity-changed"])
        self.assertIn("- Qualification `integrity-changed`:", self.render(locator))
        # The document stays readable: the pin is still bound to the same source hash.
        self.assertEqual(item["current_source_hash"], item["expected_source_hash"])

    def test_a_docling_pin_cites_its_source_location_not_record_ordinals_as_lines(self):
        prepared = self.selected_text()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE rendition_documents SET payload=json_set(payload,'$.format','docling')")
            db.commit()
        locator = prepared["rendition"] + "#line-1"
        block = self.render(locator)
        [pin] = [json.loads(match) for match in MARKER.findall(block)]
        self.assertEqual((pin["line_start"], pin["line_end"]), (None, None))
        self.assertIn("Location in the retained extraction (not source lines):", block)
        self.assertNotIn("- Lines:", block)
        self.assertEqual(self.states(block), ["current"])

    def test_a_receipt_replaced_through_correction_of_is_superseded_with_its_replacement(self):
        prepared = self.selected_text()
        block = self.render(prepared["rendition"] + "#line-1")
        newer = test_workspace.WorkspaceTests.clone_edition(self, prepared, "D2")
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("DELETE FROM aliases WHERE locator LIKE ?", (prepared["rendition"] + "#%",))
            db.execute("INSERT INTO superseded_receipts VALUES (?,?,?,?)", ("D1", "D2", newer, "2026-01-01T00:00:00Z"))
            db.commit()
        with closing(index.readonly(self.db)) as db:
            [item] = evidence.check(db, block, root=self.root)["items"]
        self.assertEqual((item["state"], item["superseded_by_receipt"], item["replacement_locator"]),
                         ("superseded", "D2", newer + "#line-1"))
        self.assertNotIn("first", json.dumps(item))


if __name__ == "__main__":
    unittest.main()
