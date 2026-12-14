"""Document validity windows and successor links, evaluated at read time against ``as_of`` (Kata 252m)."""

from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
import sqlite3
from unittest.mock import patch

from tools import backups
from tools.catalog import catalog_store as catalog
from tools.context_index import cli, context_index as index, packets, validity as reading
from tools.review_events import event_store as events
from tools.review_events import validity
from tools.review_events.review_events import ReviewError

from tests import test_workspace
from tests.support import WorkspaceCase

TEXT = b"The quarterly fund code is exactly four characters."


class ValidityCase(WorkspaceCase):
    """One selected rendition (receipt D1) plus index-only editions D2 and D3 of the same text."""
    selected_text = test_workspace.WorkspaceTests.selected_text
    clone_edition = test_workspace.WorkspaceTests.clone_edition

    def setUp(self):
        super().setUp()
        self.prepared = self.selected_text(TEXT)
        self.old = self.prepared["rendition"]
        events.initialize(self.root)  # the index binds the store ids: rebuild once they exist
        validity.initialize(self.root)
        self.build()
        self.register("D2", "S2", "A-input-2")
        self.register("D3", "S3", "A-input-3")
        self.new = self.edition("D2")
        self.newest = self.edition("D3")

    def register(self, receipt, source, artifact):
        raw = TEXT + receipt.encode()
        name = f"sources/{receipt.lower()}.txt"
        (self.root / name).write_bytes(raw)
        records = [
            {"id": source, "kind": "source", "data": {"category": "artifact", "provenance": []}},
            {"id": receipt, "kind": "receipt", "data": {"source_ids": [source], "artifact_id": artifact,
                                                       "provenance": []}},
            {"id": artifact, "kind": "artifact", "data": {
                "path": name, "parent_id": None, "receipt_id": receipt, "role": "original",
                "audience": "source", "coverage": "pending-extraction", "reason": "Synthetic edition.",
                "presence": "present", "sha256": hashlib.sha256(raw).hexdigest(), "hash_basis": "observed",
                "bytes": len(raw), "extraction": "pending", "handling_refs": [], "provenance": []}}]
        catalog.submit(self.root, records, actor="test-runner", request_id="register-" + receipt.lower(),
                       expected_state=catalog.status(self.root)["state_token"], reason="Synthetic edition")

    def edition(self, receipt):
        """An index-only edition: the rendition's rows copied under ``receipt`` with that receipt recorded."""
        path = self.clone_edition(self.prepared, receipt)
        with closing(sqlite3.connect(self.db)) as db:
            payload = json.loads(db.execute("SELECT payload FROM rendition_documents WHERE path=?", (path,)).fetchone()[0])
            payload["source"]["receipt_id"] = receipt
            db.execute("UPDATE rendition_documents SET payload=? WHERE path=?", (json.dumps(payload), path))
            db.commit()
        return path

    def state(self):
        return validity.status(self.root)["state_token"]

    def declare(self, request, receipt="D1", **fields):
        draft = {"kind": "declare", "receipt_id": receipt, "reason": "Synthetic window.", **fields}
        return validity.append(self.root, [draft], "test-runner", request, self.state())

    @property
    def config_with_editions(self):
        """The manifest plus the index-only editions, which the packet code needs context entries for."""
        extra = [{"path": path, "context": []} for path in (self.new, self.newest)]
        return {**self.config, "renditions": [*self.config["renditions"], *extra]}

    def get(self, path=None, as_of=None):
        with closing(index.readonly(self.db)) as connection:
            return packets.packet(connection, self.config_with_editions, (path or self.old) + "#line-1", 60000,
                                  root=self.root, as_of=as_of)

    def search(self, as_of=None, low="include"):
        with closing(index.readonly(self.db)) as connection:
            return index.search(connection, "quarterly fund code", 10, None, root=self.root, low_confidence=low,
                                as_of=as_of)

    def piece(self, as_of=None, path=None):
        return next(p for p in self.get(path, as_of)["pieces"] if p["path"] == (path or self.old))

    def run_cli(self, *operation):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--root", str(self.root), "--manifest", str(self.manifest), "--db", str(self.db),
                             *operation])
        return code, out.getvalue(), err.getvalue()


class States(ValidityCase):
    def test_a_receipt_without_a_declaration_is_current_and_reads_are_unchanged_without_a_store(self):
        with patch.object(validity, "read", lambda root: None):
            result = self.get()
        self.assertNotIn("as_of", result)
        self.assertTrue(all("validity" not in piece for piece in result["pieces"]))
        self.assertEqual(self.piece()["validity"], {"state": "current", "declared": False})
        self.assertEqual(self.piece()["confidence"]["level"], "normal")

    def test_each_state_and_its_inclusive_boundaries(self):
        self.declare("req-1", effective_from="2025-03-01", effective_to="2025-06-30")
        cases = (("2025-02-28", "not_yet_effective", "not-yet-effective"), ("2025-03-01", "current", None),
                 ("2025-06-30", "current", None), ("2025-07-01", "expired", "expired-document"),
                 ("2024-01-01", "not_yet_effective", "not-yet-effective"))
        for as_of, state, code in cases:
            with self.subTest(as_of=as_of):
                piece = self.piece(as_of)
                self.assertEqual(piece["validity"]["state"], state)
                codes = [r["code"] for r in piece["confidence"]["reasons"]]
                self.assertEqual(codes, [code] if code else [])
                self.assertEqual(piece["confidence"]["level"], "low" if code else "normal")
                self.assertEqual(self.get(as_of=as_of)["as_of"], as_of)

    def test_open_ended_windows(self):
        self.declare("req-1", effective_from="2025-03-01")
        self.assertEqual(self.piece("2099-01-01")["validity"]["state"], "current")
        self.assertEqual(self.piece("2025-02-28")["validity"]["state"], "not_yet_effective")
        self.declare("req-2", effective_to="2025-03-01")
        self.assertEqual(self.piece("1999-01-01")["validity"]["state"], "current")
        self.assertEqual(self.piece("2025-03-02")["validity"]["state"], "expired")

    def test_today_is_the_default_and_utc(self):
        self.declare("req-1", effective_to="2025-03-01")
        today = datetime(2025, 3, 1, 23, 59, tzinfo=timezone.utc)
        with patch.object(reading, "datetime") as clock:
            clock.now.return_value = today
            self.assertEqual(self.get()["as_of"], "2025-03-01")
            self.assertEqual(self.piece()["validity"]["state"], "current")
            clock.now.return_value = datetime(2025, 3, 2, 0, 0, tzinfo=timezone.utc)
            self.assertEqual(self.piece()["validity"]["state"], "expired")

    def test_text_is_marked_never_hidden_and_the_reason_is_stable(self):
        self.declare("req-1", effective_to="2025-01-31", superseded_by=["D2"])
        result = self.get(as_of="2025-02-01")
        piece = next(p for p in result["pieces"] if p["path"] == self.old)
        self.assertIn("quarterly fund code", piece["text"])
        [reason] = [r for r in piece["confidence"]["reasons"] if r["code"] == "expired-document"]
        self.assertIn("D1", reason["details"][0])
        self.assertIn("current successors: D2", reason["details"][0])
        self.assertIn("expired-document", result["confidence"]["reasons"])
        self.assertEqual(result["confidence"]["level"], "low")

    def test_validity_composes_with_other_low_confidence_reasons(self):
        self.declare("req-1", effective_from="2030-01-01")
        codes = [r["code"] for r in self.piece("2025-01-01")["confidence"]["reasons"]]
        self.assertEqual(codes, ["not-yet-effective"])
        with closing(sqlite3.connect(self.db)) as db:
            label = confidence_label("converted-format")
            db.execute("UPDATE document_confidence SET level='low', label=? WHERE path=?", (json.dumps(label), self.old))
            db.commit()
        codes = [r["code"] for r in self.piece("2025-01-01")["confidence"]["reasons"]]
        self.assertEqual(codes, ["converted-format", "not-yet-effective"])

    def test_a_later_declaration_replaces_and_clear_withdraws_it(self):
        self.declare("req-1", effective_to="2025-01-31")
        self.assertEqual(self.piece("2025-02-01")["validity"]["state"], "expired")
        self.declare("req-2", effective_to="2025-12-31")
        self.assertEqual(self.piece("2025-02-01")["validity"]["state"], "current")
        validity.append(self.root, [{"kind": "clear", "receipt_id": "D1", "reason": "Dates were misread."}],
                        "test-runner", "req-3", self.state())
        self.assertEqual(self.piece("2025-02-01")["validity"], {"state": "current", "declared": False})
        history = validity.read(self.root).query(receipt="D1", status="all")
        self.assertEqual([m["status"] for m in history["records"]], ["historical"] * 3)
        self.assertEqual(validity.read(self.root).query(receipt="D1")["records"], [])


class Successors(ValidityCase):
    def test_successor_links_name_locators_and_state_of_each_successor(self):
        self.register("D9", "S9", "A-input-9")
        self.declare("req-1", effective_to="2025-01-31", superseded_by=["D2", "D9"])
        block = self.piece("2025-02-01")["validity"]
        self.assertEqual([(s["receipt_id"], s["in_selection"], s["state"]) for s in block["superseded_by"]],
                         [("D2", True, "current"), ("D9", False, "current")])
        self.assertEqual(block["superseded_by"][0]["locators"], [self.new])
        self.assertEqual(block["current_successors"], [
            {"receipt_id": "D2", "locators": [self.new], "in_selection": True},
            {"receipt_id": "D9", "locators": [], "in_selection": False}])

    def test_a_chain_follows_expired_successors_to_the_one_in_force(self):
        self.declare("req-1", effective_to="2025-01-31", superseded_by=["D2"])
        self.declare("req-2", receipt="D2", effective_from="2025-02-01", effective_to="2025-05-31",
                     superseded_by=["D3"])
        self.declare("req-3", receipt="D3", effective_from="2025-06-01")
        cases = (("2025-02-15", "D2"), ("2025-07-01", "D3"))
        for as_of, current in cases:
            with self.subTest(as_of=as_of):
                block = self.piece(as_of)["validity"]
                self.assertEqual([s["receipt_id"] for s in block["current_successors"]], [current])
        # On the first day of the second edition D1 is expired and D2 is the successor in force.
        self.assertEqual(self.piece("2025-02-01", self.new)["validity"]["state"], "current")
        self.assertEqual(self.piece("2025-06-01", self.new)["validity"]["state"], "expired")
        self.assertEqual(self.piece("2025-05-31", self.newest)["validity"]["state"], "not_yet_effective")

    def test_an_expired_document_with_no_successor_says_so(self):
        self.declare("req-1", effective_to="2025-01-31")
        piece = self.piece("2025-02-01")
        self.assertEqual(piece["validity"]["current_successors"], [])
        self.assertIn("current successors: none declared", piece["confidence"]["reasons"][0]["details"][0])

    def test_successors_are_bounded_and_cycles_refused(self):
        for number in range(4, 4 + validity.MAX_SUCCESSORS):
            self.register(f"D{number}", f"S{number}", f"A-input-{number}")
        many = [f"D{number}" for number in range(2, 4 + validity.MAX_SUCCESSORS)]
        with self.assertRaisesRegex(ReviewError, "at most 16"):
            self.declare("req-1", effective_to="2025-01-31", superseded_by=many)
        self.declare("req-2", effective_to="2025-01-31", superseded_by=["D2"])
        with self.assertRaisesRegex(ReviewError, "successor cycle"):
            self.declare("req-3", receipt="D2", effective_to="2025-02-28", superseded_by=["D1"])
        with self.assertRaisesRegex(ReviewError, "supersede itself"):
            self.declare("req-4", receipt="D3", effective_to="2025-02-28", superseded_by=["D3"])
        with self.assertRaisesRegex(ReviewError, "needs effective_to"):
            self.declare("req-5", receipt="D3", effective_from="2025-02-28", superseded_by=["D2"])

    def test_a_successor_sharing_a_chain_may_be_listed_by_two_predecessors(self):
        self.declare("req-1", effective_to="2025-01-31", superseded_by=["D3"])
        self.declare("req-2", receipt="D2", effective_to="2025-01-31", superseded_by=["D3"])
        self.assertEqual(self.piece("2025-02-01", self.new)["validity"]["current_successors"][0]["receipt_id"], "D3")


class Reads(ValidityCase):
    def test_search_flags_filters_and_orders_by_validity(self):
        self.declare("req-1", effective_to="2025-01-31", superseded_by=["D2"])
        by_path = {hit["path"]: hit for hit in self.search("2025-02-01")["hits"]}
        self.assertEqual(by_path[self.old]["validity"]["state"], "expired")
        self.assertEqual(by_path[self.old]["confidence"], {"level": "low", "reasons": ["expired-document"]})
        self.assertEqual(by_path[self.new]["confidence"]["level"], "normal")
        self.assertEqual(by_path[self.new]["validity"], {"state": "current", "declared": False})
        paths = [hit["path"] for hit in self.search("2025-02-01", "last")["hits"]]
        self.assertEqual(paths[-1], self.old)
        excluded = self.search("2025-02-01", "exclude")
        self.assertNotIn(self.old, [hit["path"] for hit in excluded["hits"]])
        self.assertEqual(excluded["low_confidence_excluded"], 1)
        before = {hit["path"]: hit["validity"]["state"] for hit in self.search("2025-01-31")["hits"]}
        self.assertEqual(before[self.old], "current")
        self.assertEqual(self.search("2025-01-31", "exclude")["low_confidence_excluded"], 0)

    def test_get_many_shares_one_evaluation_and_keeps_validity_per_document(self):
        self.declare("req-1", effective_to="2025-01-31", superseded_by=["D2"])
        with closing(index.readonly(self.db)) as connection:
            many = packets.packet_many(connection, self.config_with_editions, [self.old + "#line-1", self.new + "#line-1"],
                                       format_="compact", root=self.root, as_of="2025-02-01")
        self.assertEqual(many["as_of"], "2025-02-01")
        states = {doc["path"]: doc["validity"]["state"] for doc in many["documents"].values()}
        self.assertEqual(states[self.old], "expired")
        self.assertEqual(states[self.new], "current")
        self.assertEqual(many["confidence"]["level"], "low")
        self.assertTrue(all("as_of" not in request["packet"] for request in many["requests"]))
        old_doc = next(d for d in many["documents"].values() if d["path"] == self.old)
        self.assertEqual(old_doc["confidence"]["reasons"][0]["code"], "expired-document")

    def test_compact_get_carries_validity_on_the_document(self):
        self.declare("req-1", effective_to="2025-01-31")
        compact = packets.compact_packet(self.get(as_of="2025-02-01"))
        document = compact["documents"]["d1"]
        self.assertEqual((document["validity"]["state"], compact["as_of"]), ("expired", "2025-02-01"))
        self.assertTrue(all("validity" not in piece for piece in compact["pieces"]))

    def test_documents_without_a_receipt_are_always_current(self):
        plain = ValidityCase.__mro__[1]  # WorkspaceCase
        self.assertIs(plain, WorkspaceCase)
        self.docs_path = "documents/README.md"
        with closing(index.readonly(self.db)) as connection:
            block = reading.read(connection, self.root, "2099-01-01").view(self.docs_path)
        self.assertEqual(block, {"state": "current", "declared": False})

    def test_command_line_as_of_and_status_counts(self):
        self.declare("req-1", effective_from="2025-03-01", effective_to="2025-06-30", superseded_by=["D2"])
        self.declare("req-2", receipt="D2", effective_from="2025-07-01")
        code, out, err = self.run_cli("status", "--as-of=2025-07-15")
        self.assertEqual(code, 0, err)
        counts = json.loads(out)["validity"]
        self.assertEqual((counts["as_of"], counts["documents"]), ("2025-07-15", {"current": 4, "expired": 1, "not_yet_effective": 0}))
        self.assertEqual((counts["declared_receipts"], counts["declared_documents"]), (2, 2))
        code, out, _ = self.run_cli("status", "--as-of=2025-01-01")
        self.assertEqual(json.loads(out)["validity"]["documents"], {"current": 3, "expired": 0, "not_yet_effective": 2})
        code, out, _ = self.run_cli("search", "--as-of=2025-07-15", "quarterly")
        hits = {hit["path"]: hit["validity"]["state"] for hit in json.loads(out)["hits"]}
        self.assertEqual(hits[self.old], "expired")
        code, out, _ = self.run_cli("get", self.old + "#line-1", "--as-of=2025-07-15", "--format=compact")
        self.assertEqual(json.loads(out)["documents"]["d1"]["validity"]["state"], "expired")
        code, out, _ = self.run_cli("get-many", self.old + "#line-1", "--as-of=2025-03-01")
        self.assertEqual(json.loads(out)["as_of"], "2025-03-01")
        for bad in ("2025-02-30", "yesterday", "2025-1-1"):
            with self.subTest(as_of=bad):
                code, out, err = self.run_cli("search", f"--as-of={bad}", "quarterly")
                self.assertEqual((code, out), (1, ""))
                self.assertIn("as_of", err)

    def test_status_without_a_store_reports_it_absent(self):
        with patch.object(validity, "read", lambda root: None):
            code, out, err = self.run_cli("status")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["validity"], {"store": "absent"})

    def test_an_invalid_store_refuses_the_read(self):
        self.declare("req-1", effective_to="2025-01-31")
        _, db, _ = validity.locations(self.root)
        with closing(sqlite3.connect(db, isolation_level=None)) as connection:
            connection.execute("DROP TRIGGER immutable_metadata_update")
            connection.execute("UPDATE metadata SET value='x' WHERE key='authority'")
        with self.assertRaisesRegex(index.IndexError_, "Document-validity store failed validation"):
            self.get()
        code, out, err = self.run_cli("search", "quarterly")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("failed validation", err)


class Recording(ValidityCase):
    def test_declarations_are_validated(self):
        refusals = (
            ({"kind": "declare", "receipt_id": "D1", "reason": "x"}, "needs effective_from"),
            ({"kind": "declare", "receipt_id": "D1", "reason": "x", "effective_from": "2025-02-30"}, "calendar date"),
            ({"kind": "declare", "receipt_id": "D1", "reason": "x", "effective_from": "2025/01/01"}, "YYYY-MM-DD"),
            ({"kind": "declare", "receipt_id": "D1", "reason": "x", "effective_from": "2025-03-02",
              "effective_to": "2025-03-01"}, "after effective_to"),
            ({"kind": "declare", "receipt_id": "D1", "reason": "x", "effective_to": "2025-03-01",
              "superseded_by": ["D2", "D2"]}, "distinct"),
            ({"kind": "declare", "receipt_id": "one", "reason": "x", "effective_to": "2025-03-01"}, "receipt ID"),
            ({"kind": "declare", "receipt_id": "D1", "reason": " ", "effective_to": "2025-03-01"}, "reason"),
            ({"kind": "declare", "receipt_id": "D1", "reason": "x", "effective_to": "2025-03-01",
              "source_receipt_id": "D77"}, "not in the catalog"),
            ({"kind": "declare", "receipt_id": "D77", "reason": "x", "effective_to": "2025-03-01"}, "not in the catalog"),
            ({"kind": "clear", "receipt_id": "D1", "reason": "x"}, "Nothing to clear"),
            ({"kind": "clear", "receipt_id": "D1", "reason": "x", "effective_to": "2025-03-01"}, "carries no dates"),
            ({"kind": "erase", "receipt_id": "D1", "reason": "x"}, "kind must be"),
            ({"kind": "declare", "receipt_id": "D1", "reason": "x", "effective_to": "2025-03-01", "extra": 1}, "only"),
        )
        for draft, message in refusals:
            with self.subTest(draft=draft):
                with self.assertRaisesRegex(ReviewError, message):
                    validity.append(self.root, [draft], "test-runner", "req-bad", self.state())
        self.assertEqual(validity.status(self.root)["records"], 0)

    def test_recording_is_atomic_idempotent_and_needs_no_rebuild(self):
        before = self.db.read_bytes()
        good = {"kind": "declare", "receipt_id": "D1", "reason": "Synthetic.", "effective_to": "2025-03-01"}
        with self.assertRaises(ReviewError):
            validity.append(self.root, [good, dict(good, receipt_id="D77")], "test-runner", "req-1", self.state())
        self.assertEqual(validity.status(self.root)["records"], 0)
        first = validity.append(self.root, [good], "test-runner", "req-2", self.state())
        again = validity.append(self.root, [good], "test-runner", "req-2", self.state())
        self.assertEqual((first["idempotent"], again["idempotent"]), (False, True))
        self.assertEqual(first["validity_ids"], again["validity_ids"])
        with self.assertRaisesRegex(ReviewError, "reused"):
            validity.append(self.root, [dict(good, effective_to="2025-04-01")], "test-runner", "req-2", self.state())
        with self.assertRaisesRegex(ReviewError, "Stale state"):
            validity.append(self.root, [good], "test-runner", "req-3", "0" * 64)
        self.assertEqual(self.db.read_bytes(), before)  # the index file was never touched
        self.assertEqual(self.piece("2025-03-02")["validity"]["state"], "expired")

    def test_file_intake_records_a_batch_and_refuses_a_bad_one_whole(self):
        document = {"schema": "document-validity-v1", "declarations": [
            {"kind": "declare", "receipt_id": "D1", "reason": "Stated in the policy header.",
             "effective_to": "2025-01-31", "superseded_by": ["D2"], "source_receipt_id": "D2"},
            {"kind": "declare", "receipt_id": "D2", "reason": "Stated in the policy header.",
             "effective_from": "2025-02-01"}]}
        path = self.root / "validity.json"
        path.write_text(json.dumps(document))
        out, err = io.StringIO(), io.StringIO()
        arguments = ["--root", str(self.root), "intake", str(path), "--actor", "test-runner",
                     "--request-id", "req-file", "--expected-state", self.state()]
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(validity.main(arguments), 0, err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["records"], 2)
        document["declarations"][1]["receipt_id"] = "D77"
        path.write_text(json.dumps(document))
        arguments[arguments.index("req-file")] = "req-file-2"
        arguments[-1] = self.state()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            self.assertEqual(validity.main(arguments), 1)
        self.assertEqual(validity.status(self.root)["records"], 2)
        path.write_text(json.dumps({"schema": "other", "declarations": []}))
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(validity.main(arguments), 1)

    def test_command_line_declare_list_and_clear(self):
        def run(*operation, extra=()):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = validity.main(["--root", str(self.root), *extra, *operation])
            return code, out.getvalue(), err.getvalue()
        write = ["--actor", "test-runner", "--expected-state"]
        code, out, err = run("declare", "--receipt", "D1", "--effective-to", "2025-01-31", "--superseded-by", "D2",
                             "--reason", "Synthetic.", "--request-id", "req-cli-1", *write, self.state())
        self.assertEqual(code, 0, err)
        code, out, _ = run("list")
        listed = json.loads(out)
        self.assertEqual((listed["count"], listed["records"][0]["record"]["superseded_by"]), (1, ["D2"]))
        code, out, err = run("clear", "--receipt", "D1", "--reason", "Retracted.", "--request-id", "req-cli-2",
                             *write, self.state())
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(run("list")[1])["count"], 0)
        self.assertEqual(json.loads(run("list", "--status", "all")[1])["count"], 2)
        code, _, err = run("declare", "--receipt", "D1", "--effective-to", "2025-01-31", "--reason", "x",
                           "--request-id", "req-cli-3", *write, self.state(), extra=("--max-chars", "100"))
        self.assertEqual(code, 1)
        self.assertIn("receipt budget", err)
        self.assertEqual(validity.status(self.root)["records"], 2)


class Stores(ValidityCase):
    def test_backup_verify_restore_and_audit_cover_the_store(self):
        from tools import store_audit
        self.declare("req-1", effective_to="2025-01-31")
        taken = validity.backup(self.root)
        state = validity.verified_snapshot(taken["snapshot"])
        self.assertEqual(state["records"], 1)
        self.declare("req-2", effective_to="2025-02-28")
        validity.restore(self.root, taken["snapshot"], self.state())
        self.assertEqual(validity.status(self.root)["records"], 1)
        report = store_audit.audit(self.root)
        entry = next(item for item in report["stores"] if item["store"] == "document-validity")
        self.assertTrue(entry["ok"], entry)
        self.assertEqual((entry["records"], entry["backup"] is not None), (1, True))
        self.assertTrue(backups.inventory(validity.locations(self.root)[2]))

    def test_a_tampered_store_is_flagged_by_the_audit_and_refused_by_status(self):
        from tools import store_audit
        self.declare("req-1", effective_to="2025-01-31")
        _, db, _ = validity.locations(self.root)
        with closing(sqlite3.connect(db, isolation_level=None)) as connection:
            connection.execute("DROP TRIGGER immutable_declarations_update")
            connection.execute("UPDATE declarations SET payload=replace(payload,'2025-01-31','2099-01-31')")
        report = store_audit.audit(self.root, backups=False)
        entry = next(item for item in report["stores"] if item["store"] == "document-validity")
        self.assertFalse(entry["ok"])
        with self.assertRaises(ReviewError):
            validity.status(self.root)

    def test_updates_and_deletes_abort(self):
        self.declare("req-1", effective_to="2025-01-31")
        _, db, _ = validity.locations(self.root)
        with closing(sqlite3.connect(db)) as connection:
            for statement in ("UPDATE declarations SET payload='x'", "DELETE FROM declarations",
                              "DELETE FROM batches", "UPDATE metadata SET value='x'"):
                with self.subTest(statement=statement), self.assertRaisesRegex(sqlite3.DatabaseError, "append-only"):
                    connection.execute(statement)


def confidence_label(code):
    from tools.context_index import confidence
    return confidence.label([confidence.reason(code, [code])])


class Review(ValidityCase):
    def test_a_compact_get_keeps_as_of_in_its_full_request(self):
        self.declare("req-1", effective_to="2025-01-31")
        compact = packets.compact_packet(self.get(as_of="2025-02-01"))
        self.assertEqual(compact["navigation"]["full_request"]["as_of"], "2025-02-01")
        today = packets.compact_packet(self.get())
        self.assertEqual(today["navigation"]["full_request"].get("as_of"), today["as_of"])

    def test_stale_and_superseded_results_validate_and_echo_as_of(self):
        self.declare("req-1", effective_to="2025-01-31")
        with closing(index.readonly(self.db)) as connection:
            locator = self.old + "#line-1"
            stale = packets.packet(connection, self.config_with_editions, locator, 60000, root=self.root,
                                   expected_source_hash="0" * 64, as_of="2025-02-01")
            self.assertEqual((stale["status"], stale["as_of"]), ("stale", "2025-02-01"))
            self.assertNotIn("pieces", stale)
            with self.assertRaisesRegex(index.IndexError_, "as_of"):
                packets.packet(connection, self.config_with_editions, locator, 60000, root=self.root,
                               expected_source_hash="0" * 64, as_of="2025-02-30")
            many = packets.packet_many(connection, self.config_with_editions, [locator], root=self.root,
                                       expected_source_hashes={locator: "0" * 64}, as_of="2025-02-01")
        self.assertEqual(many["as_of"], "2025-02-01")
        self.assertNotIn("as_of", many["requests"][0]["packet"])

    def test_a_full_batch_receipt_fits_the_minimum_budget(self):
        for number in range(4, 4 + 40):
            self.register(f"D{number}", f"S{number}", f"A-input-{number}")
        drafts = [{"kind": "declare", "receipt_id": f"D{number}", "reason": "Synthetic.", "effective_to": "2025-01-31"}
                  for number in range(4, 44)] * 2 + [
                  {"kind": "declare", "receipt_id": "D1", "reason": "Synthetic.", "effective_to": "2025-01-31"}] * 0
        drafts = drafts[:40]
        document = {"schema": "document-validity-v1", "declarations": drafts + [
            dict(item, effective_to="2025-02-28") for item in drafts] + [
            dict(item, effective_to="2025-03-31") for item in drafts[:20]]}
        self.assertEqual(len(document["declarations"]), 100)
        path = self.root / "full.json"
        path.write_text(json.dumps(document))
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = validity.main(["--root", str(self.root), "--max-chars", str(validity.MIN_RECEIPT_CHARS), "intake",
                                  str(path), "--actor", "test-runner", "--request-id", "req-full",
                                  "--expected-state", self.state()])
        self.assertEqual(code, 0)
        receipt = json.loads(out.getvalue())
        self.assertEqual(len(receipt["validity_ids"]), 100)
        self.assertLessEqual(len(out.getvalue()), validity.MIN_RECEIPT_CHARS)
        self.assertNotIn("snapshot", out.getvalue())
