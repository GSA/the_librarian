"""Readers serve the last published index as a snapshot; new documents are pending (Kata zdda)."""
from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import time
import unittest
import unittest.mock

from tools.context_index import context_index as index
from tools.catalog import catalog_store as catalog
from tools.context_index import proof_cache
from tools.extraction import extract
from tools.review_events import event_store as events
from tests.support import WorkspaceCase
from tests import test_workspace

DOCS = {"documents/a.md": "# Alpha\n\nalphaword is here.\n", "documents/b.md": "# Beta\n\nbetaword is here.\n"}


class SnapshotCase(WorkspaceCase):
    def setUp(self):
        super().setUp()
        (self.root / "documents").mkdir()
        for name, text in DOCS.items():
            (self.root / name).write_text(text)
        self.config["documents"] = [{"path": n, "role": "doc", "context": []} for n in DOCS]
        self.build()

    def select(self, name, text):
        (self.root / name).write_text(text)
        self.config["documents"].append({"path": name, "role": "doc", "context": []})
        self.save_config()

    def cli(self, *operation):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = index.main(["--root", str(self.root), "--manifest", str(self.manifest),
                               "--db", str(self.db), *operation])
        return code, out.getvalue(), err.getvalue()

    def strict(self):
        config, checksum = index.load_manifest(self.manifest, self.root)
        with closing(index.readonly(self.db)) as db:
            return index.freshness(db, self.root, self.manifest, self.db, config, checksum, reuse=True)


class PendingDocuments(SnapshotCase):
    def test_a_new_selected_document_is_pending_and_the_snapshot_still_answers(self):
        self.select("documents/c.md", "# Gamma\n\ngammaword is here.\n")
        for operation in (("search", "alphaword"), ("get", "documents/a.md"),
                          ("get-many", "documents/a.md", "documents/b.md"), ("outline", "documents/a.md")):
            code, out, err = self.cli(*operation)
            self.assertEqual((code, err), (0, ""), operation)
            result = json.loads(out)
            self.assertEqual((result["pending_documents"], result["pending_paths"]), (1, ["documents/c.md"]))
            self.assertRegex(result["index_published_at"], r"^\d{4}-\d\d-\d\dT")
        self.assertEqual(len(json.loads(self.cli("search", "alphaword")[1])["hits"]), 1)

    def test_pending_text_is_not_served_and_reading_it_names_the_missing_locator(self):
        self.select("documents/c.md", "# Gamma\n\ngammaword is here.\n")
        self.assertEqual(json.loads(self.cli("search", "gammaword")[1])["hits"], [])
        code, _, err = self.cli("get", "documents/c.md")
        self.assertEqual(code, 1)
        self.assertIn("Locator not indexed", err)

    def test_status_reports_pending_documents_and_stays_fresh(self):
        self.select("documents/c.md", "# Gamma\n\ngammaword is here.\n")
        status = json.loads(self.cli("status")[1])
        self.assertTrue(status["fresh"])
        self.assertEqual((status["pending_documents"], status["pending_paths"]), (1, ["documents/c.md"]))

    def test_pending_paths_are_capped_at_twenty(self):
        for number in range(25):
            self.select(f"documents/n{number:02d}.md", f"# N{number}\n\nword{number}\n")
        result = json.loads(self.cli("search", "alphaword")[1])
        self.assertEqual((result["pending_documents"], len(result["pending_paths"])), (25, 20))

    def test_publication_and_the_strict_check_still_refuse_pending_documents(self):
        self.select("documents/c.md", "# Gamma\n\ngammaword is here.\n")
        self.assertIn("manifest document set changed", self.strict())
        self.assertEqual(json.loads(self.cli("status")[1])["pending_documents"], 1)
        self.build()
        self.assertEqual(self.strict(), [])
        result = json.loads(self.cli("search", "gammaword")[1])
        self.assertEqual((len(result["hits"]), result["pending_documents"]), (1, 0))


class ChangedDocuments(SnapshotCase):
    def change(self, name="documents/a.md"):
        (self.root / name).write_text(DOCS[name] + "\nEdited after publication.\n")

    def test_a_changed_document_is_stale_alone_and_the_rest_stays_readable(self):
        self.change()
        code, out, err = self.cli("get", "documents/a.md")
        self.assertEqual((code, err), (0, ""))
        stale = json.loads(out)
        self.assertEqual((stale["status"], stale["path"]), ("stale", "documents/a.md"))
        self.assertNotIn("pieces", stale)
        self.assertEqual(json.loads(self.cli("get", "documents/b.md")[1]).get("status"), None)
        found = json.loads(self.cli("search", "alphaword")[1])
        self.assertEqual(found["hits"], [])
        self.assertEqual(found["stale_paths"], [{"path": "documents/a.md", "reason": "source-changed"}])
        self.assertEqual(len(json.loads(self.cli("search", "betaword")[1])["hits"]), 1)

    def test_get_many_marks_only_the_changed_request_stale(self):
        self.change()
        result = json.loads(self.cli("get-many", "documents/a.md", "documents/b.md")[1])
        self.assertEqual([r.get("status") for r in result["requests"]], ["stale", None])

    def test_a_document_that_disappears_is_stale_alone(self):
        (self.root / "documents/a.md").unlink()
        self.assertEqual(json.loads(self.cli("get", "documents/a.md")[1])["status"], "stale")
        self.assertEqual(json.loads(self.cli("status")[1])["stale_documents"], 1)

    def test_searching_inside_a_stale_document_is_refused_not_reported_absent(self):
        self.change()
        code, _, err = self.cli("search", "alphaword", "--path", "documents/a.md")
        self.assertEqual(code, 1)
        self.assertIn("stale", err)


class WholeIndexRefusals(SnapshotCase):
    def test_a_document_no_longer_selected_is_stale_alone(self):
        self.config["documents"] = self.config["documents"][:1]
        self.save_config()
        self.assertEqual(json.loads(self.cli("get", "documents/b.md")[1])["reason"], "deselected")
        found = json.loads(self.cli("search", "betaword")[1])
        self.assertEqual((found["hits"], found["stale_paths"]),
                         ([], [{"path": "documents/b.md", "reason": "deselected"}]))
        self.assertEqual(len(json.loads(self.cli("search", "alphaword")[1])["hits"]), 1)

    def test_a_policy_change_refuses_every_read_even_with_pending_documents(self):
        self.select("documents/c.md", "# Gamma\n\ngammaword is here.\n")
        (self.root / "config/policy.local.json").write_text(json.dumps({"excluded_name_patterns": ["zzz"]}))
        code, _, err = self.cli("search", "alphaword")
        self.assertEqual(code, 1)
        self.assertIn("metadata changed: policy_hash", err)

    def test_a_missing_pin_table_is_a_whole_index_refusal(self):
        import sqlite3
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("DROP TABLE document_pins")
        self.assertIn("pin schema missing; run build", self.strict())
        self.assertEqual(self.cli("status")[0], 1)


class RenditionSnapshot(WorkspaceCase):
    registration = test_workspace.WorkspaceTests.registration
    selected_text = test_workspace.WorkspaceTests.selected_text

    def setUp(self):
        super().setUp()
        # Stores changed within two seconds are never remembered (git's racily-clean rule): age the clock.
        clock = unittest.mock.patch.object(proof_cache, "_now_ns", lambda: time.time_ns() + 3 * 10 ** 9)
        clock.start()
        self.addCleanup(clock.stop)
        events.initialize(self.root)  # before the build: the store's identity is part of the index
        self.prepared = self.selected_text()
        self.path = self.prepared["rendition"]

    def cli(self, *operation):
        return SnapshotCase.cli(self, *operation)

    def newer_version(self, **overrides):
        raw = b"a newer revision of the notes\n"
        (self.root / "sources/notes-v2.txt").write_bytes(raw)
        original = catalog.read_records(self.root, receipt="D1")["records"]
        original = next(r for r in original if r["data"].get("role") == "original")
        records = [
            {"id": "S2", "kind": "source", "data": {"category": "artifact", "provenance": []}},
            {"id": "D2", "kind": "receipt", "data": {"source_ids": ["S2"], "artifact_id": "A-two",
                                                     "provenance": []}},
            {"id": "A-two", "kind": "artifact", "data": {
                **original["data"], **overrides, "path": "sources/notes-v2.txt", "receipt_id": "D2",
                "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}},
            {"id": "R-two", "kind": "relationship", "data": {
                "from_id": "A-two", "to_id": original["id"], "relation": "version-of",
                "scope": "Synthetic.", "basis": "reported", "provenance": []}}]
        catalog.submit(self.root, records, actor="test-runner", request_id="newer-version",
                       expected_state=catalog.status(self.root)["state_token"], reason="Newer revision")

    def select_edition(self, receipt="D2", audience_ok=True):
        """Select a (pending) rendition of receipt ``receipt`` in the live manifest."""
        self.config["renditions"].append({
            "path": f"data/extractions/.local/{receipt}/{'a' * 64}/extraction.json", "sha256": "b" * 64,
            "receipt_id": receipt, "format": "text", "context": ["documents/AGENTS.md"]})
        self.save_config()

    def test_a_replacement_the_manifest_selects_supersedes_and_is_never_served_as_current(self):
        self.assertEqual(json.loads(self.cli("get", self.path)[1]).get("status"), None)
        self.newer_version()
        # Not selected yet (unqualified or still pending review): the published edition stays readable.
        self.assertNotIn("status", json.loads(self.cli("get", self.path)[1]))
        self.select_edition()
        result = json.loads(self.cli("get", self.path)[1])
        self.assertEqual((result["status"], result["reason"]), ("stale", "superseded"))
        self.assertNotIn("pieces", result)
        found = json.loads(self.cli("search", "first")[1])
        self.assertNotIn(self.path, {hit["path"] for hit in found["hits"]})
        self.assertEqual(found["stale_paths"], [{"path": self.path, "reason": "superseded"}])
        self.assertEqual(found["pending_documents"], 1)
        self.assertNotIn("status", json.loads(self.cli("get", "documents/AGENTS.md")[1]))

    def test_a_newer_version_in_another_audience_never_hides_the_published_edition(self):
        self.newer_version(audience="human")
        self.select_edition()
        self.assertNotIn("status", json.loads(self.cli("get", self.path)[1]))

    def test_an_excluded_newer_version_never_hides_the_published_edition(self):
        self.newer_version(coverage="excluded")
        self.select_edition()
        self.assertNotIn("status", json.loads(self.cli("get", self.path)[1]))

    def test_selection_scoped_reads_use_the_published_selection_not_pending_additions(self):
        self.select_edition()  # pending: the live manifest names D2, the published index does not
        code, out, err = self.cli("catalog", "--selected", "--summary")
        self.assertEqual((code, err), (0, ""))
        found = json.loads(out)
        self.assertEqual((found["state"]["scope"], found["pending_documents"]), ("published-selection", 1))
        records = json.loads(self.cli("catalog", "--selected", "--limit", "50")[1])["records"]
        self.assertEqual({r["data"].get("receipt_id") for r in records if r["kind"] == "artifact"}, {"D1"})
        code, out, err = self.cli("review-events")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["pending_documents"], 1)

    def test_review_events_max_chars_covers_the_snapshot_fields(self):
        # The packet echoes max_chars, so measure with a budget of the same width.
        plain = self.cli("review-events", "--max-chars", "5000")[1]
        self.select_edition()  # a pending path now rides in the response
        stamped = self.cli("review-events", "--max-chars", "5000")[1]
        self.assertGreater(len(stamped), len(plain))
        code, out, err = self.cli("review-events", "--max-chars", str(len(stamped) - 1))
        self.assertEqual((code, out), (1, ""))
        self.assertIn("exceeds max_chars", err)
        self.assertEqual(self.cli("review-events", "--max-chars", str(len(stamped)))[0], 0)

    def test_two_published_editions_of_one_chain_are_both_superseded_by_a_shared_pending_successor(self):
        """A1 and A2 published, A2 version-of A1; A3 and A4 newer; pending A4 is selected."""
        self.second_published_edition()
        chain = [("A-three", "D3", "A-two"), ("A-four", "D4", "A-three")]
        for artifact, receipt, parent in chain:
            self.chain_version(artifact, receipt, parent)
        self.select_edition("D4")
        reasons = {item["path"]: item["reason"]
                   for item in json.loads(self.cli("search", "first")[1])["stale_paths"]}
        self.assertEqual(reasons, {self.path: "superseded", self.second: "superseded"})
        for path in (self.path, self.second):
            self.assertEqual(json.loads(self.cli("get", path)[1])["status"], "stale")

    def second_published_edition(self):
        """Publish a second selected rendition (D2) whose original is a newer version of D1's."""
        raw = b"second edition\r\nof the notes\n"
        (self.root / "sources/notes2.txt").write_bytes(raw)
        original = next(r for r in catalog.read_records(self.root, receipt="D1")["records"]
                        if r["data"].get("role") == "original")
        records = [
            {"id": "S2", "kind": "source", "data": {"category": "artifact", "provenance": []}},
            {"id": "D2", "kind": "receipt", "data": {"source_ids": ["S2"], "artifact_id": "A-two",
                                                     "provenance": []}},
            {"id": "A-two", "kind": "artifact", "data": {
                **original["data"], "path": "sources/notes2.txt", "receipt_id": "D2",
                "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}},
            {"id": "R-two", "kind": "relationship", "data": {
                "from_id": "A-two", "to_id": original["id"], "relation": "version-of",
                "scope": "Synthetic.", "basis": "reported", "provenance": []}}]
        catalog.submit(self.root, records, actor="test-runner", request_id="second-edition",
                       expected_state=catalog.status(self.root)["state_token"], reason="Second edition")
        extract.run(self.root, "prepare", "D2", "text")
        extract.run(self.root, "verify", "D2", "text")
        prepared = extract.run(self.root, "prepare", "D2", "text")
        extract.run(self.root, "register", "D2", "text", "test-runner", catalog.status(self.root)["state_token"])
        child = next(r for r in catalog.read_records(self.root, receipt="D2")["records"]
                     if r["kind"] == "artifact" and r["data"]["role"] == "generated-rendition")
        child["data"]["coverage"] = "indexed"
        catalog.submit(self.root, [child], actor="test-runner", request_id="select-second",
                       expected_state=catalog.status(self.root)["state_token"], reason="Select")
        self.second = prepared["rendition"]
        self.config["renditions"].append({"path": self.second, "sha256": prepared["rendition_sha256"],
                                          "receipt_id": "D2", "format": "text",
                                          "context": ["documents/AGENTS.md"]})
        self.save_config()
        self.build_published()

    def build_published(self):
        SnapshotCase.build(self)

    def chain_version(self, artifact, receipt, parent, *, canonical=True, **overrides):
        original = next(r for r in catalog.read_records(self.root, receipt="D1")["records"]
                        if r["data"].get("role") == "original")
        raw = f"edition {artifact}\n".encode()
        (self.root / f"sources/{artifact}.txt").write_bytes(raw)
        sid = "S" + receipt[1:]
        records = [
            {"id": sid, "kind": "source", "data": {"category": "artifact", "provenance": []}},
            {"id": receipt, "kind": "receipt", "data": {
                "source_ids": [sid], "artifact_id": artifact if canonical else "A-canon-" + receipt,
                "provenance": []}},
            {"id": artifact, "kind": "artifact", "data": {
                **original["data"], "path": f"sources/{artifact}.txt", "receipt_id": receipt,
                "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw), **overrides}},
            {"id": "R-" + artifact, "kind": "relationship", "data": {
                "from_id": artifact, "to_id": parent, "relation": "version-of",
                "scope": "Synthetic.", "basis": "reported", "provenance": []}}]
        if not canonical:  # the receipt's canonical original is another artifact: this one is a stray claim
            records.append({"id": "A-canon-" + receipt, "kind": "artifact", "data": {
                **records[2]["data"], "path": f"sources/canon-{receipt}.txt"}})
            (self.root / f"sources/canon-{receipt}.txt").write_bytes(raw)
        catalog.submit(self.root, records, actor="test-runner", request_id="chain-" + artifact,
                       expected_state=catalog.status(self.root)["state_token"], reason="Chain")

    def test_a_stale_rendition_is_left_out_of_every_selected_read(self):
        from tools.intake import store
        store.initialize(self.root)
        from tools.context_index import cli
        import argparse

        def scoped():
            args = argparse.Namespace(manifest=str(self.manifest), db=str(self.db))
            selection = cli.Selection(self.root, args)
            page = json.loads(self.cli("catalog", "--selected", "--limit", "100")[1])
            return (selection.receipts,
                    {r["id"] for r in page["records"] if r["kind"] == "receipt"})
        receipts, catalog_receipts = scoped()
        self.assertEqual(receipts, ["D1"])
        self.assertEqual(json.loads(self.cli("omission", "--receipt", "D1")[1])["status"], "indexed")
        self.assertIn("D1", catalog_receipts)
        self.newer_version()
        self.select_edition()  # D2 supersedes the published D1
        receipts, catalog_receipts = scoped()
        self.assertEqual((receipts, catalog_receipts & {"D1"}), ([], set()))
        # Review events and the omission lookup read the same filtered selection.
        self.assertNotEqual(json.loads(self.cli("omission", "--receipt", "D1")[1])["status"], "indexed")
        self.assertEqual(json.loads(self.cli("review-events")[1])["pending_documents"], 1)
        self.assertEqual(json.loads(self.cli("get", "documents/AGENTS.md")[1]).get("status"), None)

    def chain_status(self, *hops):
        """Status of the published D1 after a pending D4 tops a chain of ``hops`` built from D1."""
        original = next(r["id"] for r in catalog.read_records(self.root, receipt="D1")["records"]
                        if r["data"].get("role") == "original")
        parent = original
        for number, (options, overrides) in enumerate(hops, start=2):
            artifact = f"A-hop{number}"
            self.chain_version(artifact, f"D{number}", parent, **options, **overrides)
            parent = artifact
        self.select_edition(f"D{len(hops) + 1}")
        return json.loads(self.cli("get", self.path)[1]).get("status")

    def test_a_valid_chain_to_a_pending_selected_edition_supersedes(self):
        self.assertEqual(self.chain_status(({}, {}), ({}, {}), ({}, {})), "stale")

    def test_a_disallowed_intermediate_hop_ends_the_walk(self):
        self.assertIsNone(self.chain_status(({}, {"path": "forbidden/hop.txt"}), ({}, {}), ({}, {})))

    def test_an_excluded_intermediate_hop_ends_the_walk(self):
        self.assertIsNone(self.chain_status(({}, {"coverage": "excluded"}), ({}, {}), ({}, {})))

    def test_an_other_audience_intermediate_hop_ends_the_walk(self):
        self.assertIsNone(self.chain_status(({}, {"audience": "human"}), ({}, {}), ({}, {})))

    def test_a_noncanonical_terminal_edition_does_not_supersede(self):
        self.assertIsNone(self.chain_status(({}, {}), ({"canonical": False}, {})))

    def test_selection_scoped_reads_refuse_a_whole_index_change(self):
        (self.root / "config/policy.local.json").write_text(json.dumps({"excluded_name_patterns": ["zzz"]}))
        for operation in (("catalog", "--selected"), ("review-events",)):
            code, out, err = self.cli(*operation)
            self.assertEqual((code, out), (1, ""), operation)
            self.assertIn("Index is stale", err)

    def test_a_snapshot_change_during_a_selection_scoped_read_is_refused(self):
        from tools.context_index import cli
        real = cli.Selection.recheck

        def drift(selection):
            self.select_edition("D3")  # a pending addition lands while the read is assembled
            return real(selection)
        with unittest.mock.patch.object(cli.Selection, "recheck", drift):
            code, out, err = self.cli("review-events")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("became stale during read", err)

    def test_required_context_from_a_changed_document_is_not_served_as_current(self):
        agents = self.root / "documents/AGENTS.md"
        agents.write_text(agents.read_text() + "\nEdited after publication.\n")
        result = json.loads(self.cli("get", self.path)[1])
        self.assertEqual((result["status"], result["stale_context_path"]), ("stale", "documents/AGENTS.md"))
        self.assertNotIn("pieces", result)

    def test_outline_of_a_stale_document_is_text_free_stale(self):
        agents = self.root / "documents/AGENTS.md"
        agents.write_text(agents.read_text() + "\nEdited after publication.\n")
        self.assertEqual(json.loads(self.cli("outline", "documents/AGENTS.md")[1])["status"], "stale")
        self.assertNotIn("sections", json.loads(self.cli("outline", "documents/AGENTS.md")[1]))
        self.assertNotIn("status", json.loads(self.cli("outline", "documents/README.md")[1]))

    def edit_original(self):
        original = self.root / "sources/notes.txt"
        original.write_bytes(original.read_bytes() + b"edited\n")

    def test_a_stale_bare_rendition_outline_is_text_free_and_names_its_receipt(self):
        self.make_stale()
        for command in ("outline", "get"):
            result = json.loads(self.cli(command, self.path)[1])
            self.assertEqual((result["status"], result["receipt_id"]), ("stale", "D1"), command)
            self.assertNotIn("sections", result)
            self.assertNotIn("pieces", result)
        code, out, err = self.cli("outline", self.path + "#no-such-anchor")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Locator not indexed", err)

    def make_stale(self):
        self.newer_version()
        self.select_edition()

    def test_a_contradicted_registration_makes_that_rendition_stale_alone(self):
        child = next(r for r in catalog.read_records(self.root, receipt="D1")["records"]
                     if r["data"].get("role") == "generated-rendition")
        child["data"]["coverage"] = "deferred"
        catalog.submit(self.root, [child], actor="test-runner", request_id="contradict",
                       expected_state=catalog.status(self.root)["state_token"], reason="Contradiction")
        self.assertEqual(json.loads(self.cli("get", self.path)[1])["reason"], "registration-changed")
        self.assertNotIn("status", json.loads(self.cli("get", "documents/AGENTS.md")[1]))

    def count_store_opens(self):
        from tools.catalog import pins
        return unittest.mock.patch.object(pins, "snapshot", wraps=pins.snapshot)

    def test_a_current_snapshot_read_opens_no_catalog_snapshot_beyond_the_freshness_proof(self):
        self.cli("search", "first")  # warms the freshness proof
        with self.count_store_opens() as opened:
            self.cli("search", "first")
            self.cli("get", self.path)
        self.assertEqual(opened.call_count, 0, "a proof-cache hit must not scan the catalog again")

    def test_repeated_reads_under_pin_drift_open_the_stores_once_not_per_item(self):
        for number in range(2, 6):  # pending additions drift the live manifest, not the published pins
            self.select_edition(f"D{number}")
        self.cli("search", "first")
        with self.count_store_opens() as opened:
            for _ in range(4):
                self.cli("search", "first")
        self.assertEqual(opened.call_count, 0, "the classification is remembered while nothing changed")
        self.select_edition("D9")
        with self.count_store_opens() as opened:
            self.cli("search", "first")
        self.assertLessEqual(opened.call_count, 3, "one pass per store, never one per document")

    def test_an_unchanged_rendition_stays_current_after_unrelated_catalog_writes(self):
        catalog.submit(self.root, [{"id": "S9", "kind": "source",
                                    "data": {"category": "artifact", "provenance": []}}],
                       actor="test-runner", request_id="unrelated",
                       expected_state=catalog.status(self.root)["state_token"], reason="Unrelated")
        self.assertTrue(json.loads(self.cli("search", "first")[1])["hits"])


class MatchCards(SnapshotCase):
    def setUp(self):
        from tools.review_events import event_store
        WorkspaceCase.setUp(self)
        event_store.initialize(self.root)  # before the build: the store's identity is part of the index
        (self.root / "documents").mkdir()
        for name, text in DOCS.items():
            (self.root / name).write_text(text)
        self.config["documents"] = [{"path": n, "role": "doc", "context": []} for n in DOCS]
        self.build()

    def test_match_cards_carries_snapshot_metadata_on_every_path(self):
        self.select("documents/c.md", "# Gamma\n\ngammaword is here.\n")
        code, out, err = self.cli("match-cards", "What is the escalation path?")  # no card store
        self.assertEqual((code, err), (0, ""))
        found = json.loads(out)
        self.assertEqual((found["pending_documents"], found["pending_paths"]), (1, ["documents/c.md"]))
        self.assertRegex(found["index_published_at"], r"^\d{4}-")

    def test_a_snapshot_change_during_match_cards_is_refused(self):
        from tools.context_index import cards as reading
        real = reading._Read.recheck

        def drift(read):
            self.select("documents/c.md", "# Gamma\n\ngammaword is here.\n")
            return real(read)
        with unittest.mock.patch.object(reading._Read, "recheck", drift):
            code, out, err = self.cli("match-cards", "What is the escalation path?")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("became stale during read", err)

    def test_match_cards_refuses_a_whole_index_change(self):
        (self.root / "config/policy.local.json").write_text(json.dumps({"excluded_name_patterns": ["zzz"]}))
        code, out, err = self.cli("match-cards", "What is the escalation path?")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Index is stale", err)


class StrictConsumers(SnapshotCase):
    def test_evals_refuse_pending_documents(self):
        from tools.evals import runner
        self.select("documents/c.md", "# Gamma\n\ngammaword is here.\n")
        document = {"cases": [{"id": "c1", "origin": "synthetic", "query": "alphaword", "k": 3,
                               "expect_paths": ["documents/a.md"]}]}
        with self.assertRaisesRegex(runner.EvalError, "Index is stale"):
            runner.run(self.root, document, "0" * 64, manifest=self.manifest, db=self.db)
        self.build()
        self.assertEqual(runner.run(self.root, document, "0" * 64, manifest=self.manifest,
                                    db=self.db)["aggregates"]["cases"], 1)


class BeforeAfterEval(unittest.TestCase):
    def test_the_eval_reports_no_refusal_and_no_fresh_read_of_the_edited_document(self):
        from tools.diagnostics import snapshot_eval
        result = snapshot_eval.run(snapshot_eval.Path(__file__).resolve().parents[1], 6, 2)
        self.assertEqual((result["refused_reads"], result["pending_reported"],
                          result["edited_document_reads_served_as_fresh"],
                          result["publish_cycles_until_added_searchable"]), (0, 2, 0, 1))


if __name__ == "__main__":
    unittest.main()
