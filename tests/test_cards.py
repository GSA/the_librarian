"""Operator-approved answer cards: an append-only store, matched only while every quote still resolves (Kata a199)."""

from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from unittest.mock import patch

from tools import store_audit
from tools.context_index import cards as reading, cli, context_index as index, flags
from tools.review_events import cards, corrections, event_store as events, learnings
from tools.review_events.review_events import ReviewError

from tests.support import ROOT, WorkspaceCase, clone_release

POLICY = """# Retention policy

Backups are kept for 30 days before deletion.
Logs are reviewed weekly by the operations team.

## Exceptions

Legal holds suspend deletion.
"""
QUOTE = "Backups are kept for 30 days"
LOCATOR = "documents/policy.md#retention-policy"
QUESTION = "How long are backups kept?"
ANSWER = "Thirty days, unless a legal hold applies."
DOCUMENT = {"type": "document", "receipt_id": "D1", "locator": "sources/README.txt#retention"}
DAY = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)


class CardCase(WorkspaceCase):
    def setUp(self):
        super().setUp()
        (self.root / "documents").mkdir()
        self.write(POLICY)
        self.config["documents"] = [{"path": "documents/policy.md", "role": "policy", "context": []}]
        self.registration()
        events.initialize(self.root)
        corrections.initialize(self.root)
        learnings.initialize(self.root)
        cards.initialize(self.root)
        self.build()
        self.counter = 0
        self.home, self.store_db, self.backup_home = cards.locations(self.root)

    def write(self, text):
        (self.root / "documents/policy.md").write_text(text)

    def request(self):
        self.counter += 1
        return f"req-{self.counter}"

    def propose(self, question=QUESTION, answer=ANSWER, claims=None, **fields):
        claims = claims if claims is not None else [{"locator": LOCATOR, "quote": QUOTE}]
        drafts = [{"question": question, "answer": answer, "claims": claims, **fields}]
        return cards.append(self.root, drafts, "operator-1", self.request())["entry_ids"][0]

    def decide(self, card_id, decision="approved", actor="operator-2"):
        drafts = [{"card_id": card_id, "decision": decision, "reason": "Checked against the policy."}]
        return cards.append(self.root, drafts, actor, self.request())

    def approved(self, **fields):
        card_id = self.propose(**fields)
        self.decide(card_id)
        return card_id

    def match(self, question=QUESTION, **options):
        return reading.match(self.root, question, **options)

    def reasons(self, result):
        return [reason["code"] for item in result["stale"] for reason in item["reasons"]]

    def cli(self, *args, module="tools.review_events.cards"):
        return subprocess.run([sys.executable, "-m", module, "--root", str(self.root), *args],
                              cwd=ROOT, capture_output=True, text=True, stdin=subprocess.DEVNULL)

    def tamper(self, *statements):
        with closing(sqlite3.connect(self.store_db, isolation_level=None)) as connection:
            for statement in statements:
                connection.execute(statement)
        os.chmod(self.store_db, 0o600)


class Matching(CardCase):
    def test_an_approved_card_whose_quotes_still_resolve_is_matched(self):
        card_id = self.approved()
        result = self.match("how long are the backups kept")
        self.assertEqual((result["status"], result["stale"]), ("matched", []))
        [found] = result["matches"]
        self.assertEqual((found["card_id"], found["status"], found["answer"], found["approved_by"]),
                         (card_id, "matched", ANSWER, "operator-2"))
        [claim] = found["claims"]
        self.assertEqual((claim["locator"], claim["quote"], claim["receipt_id"]), (LOCATOR, QUOTE, None))
        self.assertEqual(len(claim["source_hash"]), 64)
        self.assertIn("not independent evidence", result["notice"])

    def test_only_approved_cards_are_matched(self):
        proposed = self.propose()
        self.assertEqual(self.match()["status"], "no_match")
        self.decide(proposed)
        self.assertEqual(self.match()["status"], "matched")
        self.decide(proposed, "retired")
        result = self.match()
        self.assertEqual((result["status"], result["matches"], result["stale"]), ("no_match", [], []))
        with self.assertRaisesRegex(ReviewError, "retired"):
            self.decide(proposed)

    def test_questions_match_on_shared_terms_not_on_unrelated_ones(self):
        self.approved()
        self.assertEqual(self.match("backups kept how long")["status"], "matched")
        for other in ("What is the password policy?", "How long are logs reviewed?", "backups"):
            with self.subTest(other=other):
                self.assertEqual(self.match(other)["status"], "no_match")
        with self.assertRaisesRegex(index.IndexError_, "function word"):
            self.match("what is the")

    def test_no_store_and_no_card_are_no_match_not_errors(self):
        self.assertEqual(self.match()["status"], "no_match")
        self.store_db.unlink()
        result = self.match()
        self.assertEqual((result["status"], result["store"]), ("no_match", "absent"))

    def test_ranking_prefers_the_closer_question_then_the_newer_card_and_honors_the_limit(self):
        near = self.approved(question="How long are backups kept before deletion?")
        exact = self.approved(question="How long are backups kept?", answer="Exact.")
        newer = self.approved(question="How long are backups kept?", answer="Newer exact.")
        result = self.match()
        self.assertEqual([m["card_id"] for m in result["matches"]], [newer, exact, near])
        self.assertEqual(len(self.match(limit=1)["matches"]), 1)
        for bad in (0, 11, True):
            with self.subTest(limit=bad), self.assertRaisesRegex(index.IndexError_, "limit"):
                self.match(limit=bad)

    def test_a_changed_source_makes_the_card_stale_without_its_answer(self):
        card_id = self.approved()
        self.write(POLICY.replace("Logs are", "Logs were"))  # the quote still resolves; the source differs
        result = self.match()  # the published snapshot answers; only this document is stale
        [stale] = result["stale"]
        self.assertEqual((stale["card_id"], stale["status"]), (card_id, "stale"))
        self.assertEqual([r["code"] for r in stale["reasons"]], ["source-changed-since-publication"])
        self.assertNotIn("answer", stale)
        self.build()
        result = self.match()
        self.assertEqual((result["status"], result["matches"]), ("no_match", []))
        [stale] = result["stale"]
        self.assertEqual((stale["card_id"], stale["status"]), (card_id, "stale"))
        self.assertNotIn("answer", stale)
        [reason] = stale["reasons"]
        self.assertEqual((reason["code"], reason["locator"]), ("source-changed", LOCATOR))
        self.assertNotEqual(reason["recorded_source_hash"], reason["current_source_hash"])
        self.assertNotIn(ANSWER, json.dumps(result["stale"]))

    def test_a_quote_that_no_longer_resolves_is_stale(self):
        self.approved()
        self.write(POLICY.replace("30 days", "90 days"))
        self.build()
        self.assertEqual(sorted(set(self.reasons(self.match()))), ["quote-not-found", "source-changed"])
        self.write(POLICY.replace("# Retention policy", "# Retention rules"))
        self.build()
        self.assertEqual(sorted(set(self.reasons(self.match()))), ["locator-missing", "source-changed"])

    def test_a_document_that_left_the_selection_is_stale(self):
        self.approved()
        self.config["documents"] = [{"path": "documents/other.md", "role": "policy", "context": []}]
        (self.root / "documents/other.md").write_text("# Other\n\nUnrelated text.\n")
        self.build()
        self.assertEqual(self.reasons(self.match()), ["document-missing"])

    def test_an_open_correction_makes_the_card_stale_until_it_is_resolved(self):
        self.approved()
        state = corrections.status(self.root)["state_token"]
        drafts = [{"kind": "dispute", "locator": LOCATOR, "claim": QUOTE, "summary": "The schedule says 90.",
                   "source": DOCUMENT}]
        opened = corrections.append(self.root, drafts, "operator-1", "req-c1", state)["correction_ids"][0]
        result = self.match()
        self.assertEqual((result["status"], self.reasons(result)), ("no_match", ["open-correction"]))
        self.assertEqual(result["stale"][0]["reasons"][0]["correction_ids"], [opened])
        state = corrections.status(self.root)["state_token"]
        confirm = [{"kind": "confirm", "summary": "Settled.", "source": DOCUMENT, "resolves": [opened]}]
        corrections.append(self.root, confirm, "operator-1", "req-c2", state)
        self.assertEqual(self.match()["status"], "matched")

    def test_an_unrelated_open_correction_does_not_stale_the_card(self):
        self.approved()
        state = corrections.status(self.root)["state_token"]
        drafts = [{"kind": "dispute", "locator": "documents/policy.md#exceptions",
                   "claim": "Legal holds suspend deletion.", "summary": "Audits too.", "source": DOCUMENT}]
        corrections.append(self.root, drafts, "operator-1", "req-c1", state)
        self.assertEqual(self.match()["status"], "matched")

    def test_a_whole_index_change_is_refused_even_when_no_card_could_match(self):
        policy_file = self.root / "config/policy.local.json"
        policy_file.write_text(json.dumps({"excluded_name_patterns": ["zzz"]}))  # whole-index input changed
        with self.assertRaisesRegex(index.IndexError_, "stale"):
            self.match("What is the escalation path?")  # empty store
        policy_file.unlink()
        self.approved()
        policy_file.write_text(json.dumps({"excluded_name_patterns": ["zzz"]}))
        with self.assertRaisesRegex(index.IndexError_, "stale"):
            self.match("What is the escalation path?")  # approved card, unrelated question
        self.store_db.unlink()
        with self.assertRaisesRegex(index.IndexError_, "stale"):
            self.match()  # absent store

    def test_a_recorded_integrity_flag_makes_the_card_stale(self):
        self.approved()
        before = flags.identity(self.db)
        report = {"checked": 1, "mismatches": 1, "items": [{"path": "documents/policy.md", "kind": "extraction",
                  "problem": "hash-mismatch", "expected": "0" * 64, "found": "1" * 64}]}
        self.assertTrue(flags.record(self.db, report, "now", before))
        self.assertEqual(self.reasons(self.match()), ["integrity-changed"])

    def test_card_text_is_never_indexed_searched_or_returned_by_get(self):
        digest = hashlib.sha256(self.db.read_bytes()).hexdigest()
        self.approved(question="What zzcardtermalpha applies?", answer="The zzcardtermbeta rule applies.")
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), digest)  # recording needs no rebuild
        with closing(index.readonly(self.db)) as connection:
            for term in ("zzcardtermalpha", "zzcardtermbeta"):
                self.assertEqual(index.search(connection, term, 10, None, root=self.root)["hits"], [])
            self.assertEqual(connection.execute("SELECT count(*) FROM search_fts WHERE search_fts MATCH ?",
                                                ("zzcardtermbeta",)).fetchone()[0], 0)
        self.assertEqual(self.match("What zzcardtermalpha applies?")["status"], "matched")
        self.assertNotIn("zzcardtermbeta", json.dumps(self.search_everything()))

    def search_everything(self):
        with closing(index.readonly(self.db)) as connection:
            config = index.load_manifest(self.manifest, self.root)[0]
            from tools.context_index import packets
            return packets.packet(connection, config, LOCATOR, 30000, root=self.root)

    def test_a_damaged_store_refuses_the_read(self):
        self.approved()
        self.tamper("DROP TRIGGER immutable_entries_update", "UPDATE entries SET payload_hash='0'")
        with self.assertRaisesRegex(index.IndexError_, "failed validation"):
            self.match()


class Recording(CardCase):
    def test_a_card_records_its_located_claims_and_the_approver(self):
        card_id = self.propose(question="  How long are backups kept? ")
        snapshot = cards.read(self.root)
        [view] = snapshot.query()["cards"]
        self.assertEqual((view["card"]["card_id"], view["status"], view["approved_by"]), (card_id, "proposed", None))
        [claim] = view["card"]["claims"]
        self.assertEqual((claim["path"], claim["quote_sha256"] == cards.quote_hash(QUOTE)),
                         ("documents/policy.md", True))
        self.decide(card_id)
        [view] = cards.read(self.root).query(status="approved")["cards"]
        self.assertEqual((view["approved_by"], view["card"]["actor"]), ("operator-2", "operator-1"))
        self.assertEqual(cards.read(self.root).state["by_status"], {"proposed": 0, "approved": 1, "retired": 0})

    def test_a_quote_must_be_in_the_fresh_index_text(self):
        before = cards.status(self.root)["state_token"]
        for claims, message in (
                ([{"locator": LOCATOR, "quote": "Backups are kept forever"}], "not in the indexed text"),
                ([{"locator": "documents/policy.md#nowhere", "quote": QUOTE}], "not indexed"),
                ([], "1 to 5"), ([{"locator": LOCATOR, "quote": QUOTE, "extra": 1}], "exactly"),
                ([{"locator": LOCATOR, "quote": QUOTE}] * 2, "Duplicate")):
            with self.subTest(message=message), self.assertRaisesRegex(Exception, message):
                self.propose(claims=claims)
        self.write(POLICY + "\nMore.\n")
        with self.assertRaisesRegex(ReviewError, "stale"):
            self.propose()
        self.assertEqual(cards.status(self.root)["state_token"], before)

    def test_approval_is_refused_when_the_card_no_longer_verifies(self):
        card_id = self.propose()
        self.write(POLICY.replace("30 days", "90 days"))
        self.build()
        with self.assertRaisesRegex(ReviewError, "does not verify"):
            self.decide(card_id)
        self.decide(card_id, "retired")  # a failing card can still be retired

    def test_invalid_submissions_and_decisions_are_refused(self):
        card_id = self.approved()
        with self.assertRaisesRegex(ReviewError, "already approved"):
            self.decide(card_id)
        with self.assertRaisesRegex(ReviewError, "unknown card"):
            self.decide("crd-" + "0" * 20)
        for fields in ({"question": ""}, {"answer": "x" * 4001}, {"question": "has\x00nul"},
                       {"learning_id": "nope"}):
            with self.subTest(fields=fields), self.assertRaises(ReviewError):
                self.propose(**fields)
        with self.assertRaisesRegex(ReviewError, "decision must be"):
            self.decide(card_id, "proposed")
        with self.assertRaisesRegex(ReviewError, "reason"):
            cards.append(self.root, [{"card_id": card_id, "decision": "retired", "reason": ""}], "o", self.request())

    def test_a_retry_is_idempotent_and_a_changed_payload_is_refused(self):
        drafts = [{"question": QUESTION, "answer": ANSWER, "claims": [{"locator": LOCATOR, "quote": QUOTE}]}]
        first = cards.append(self.root, drafts, "operator-1", "req-same")
        again = cards.append(self.root, drafts, "operator-1", "req-same")
        self.assertEqual((again["idempotent"], again["entry_ids"]), (True, first["entry_ids"]))
        with self.assertRaisesRegex(ReviewError, "different actor or payload"):
            cards.append(self.root, [{**drafts[0], "answer": "Other."}], "operator-1", "req-same")
        with self.assertRaisesRegex(ReviewError, "Stale state"):
            cards.append(self.root, drafts, "operator-1", "req-new", "0" * 64)

    def test_the_store_is_bounded(self):
        with patch.object(cards, "MAX_ENTRIES", 1):
            self.propose()
            with self.assertRaisesRegex(ReviewError, "store is full"):
                self.propose()

    def test_only_an_accepted_learning_can_be_promoted(self):
        learned = learnings.append(self.root, [{"kind": "question", "summary": "How long are backups kept?",
                                                "basis": "reported"}], "agent:pi", "req-l1")
        [learning_id] = learned["entry_ids"]
        with self.assertRaisesRegex(ReviewError, "accepted learning"):
            self.propose(learning_id=learning_id)
        with self.assertRaisesRegex(ReviewError, "unknown learning"):
            self.propose(learning_id="lrn-" + "0" * 20)
        learnings.append(self.root, [{"learning_id": learning_id, "disposition": "accepted", "reason": "Seen."}],
                         "operator-1", "req-l2")
        card_id = self.approved(learning_id=learning_id)
        self.assertEqual(self.match()["matches"][0]["learning_id"], learning_id)
        self.assertEqual(cards.read(self.root).by_id[card_id]["learning_id"], learning_id)

    def test_recording_never_changes_the_index_or_the_other_stores(self):
        before = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in
                  (self.db, corrections.locations(self.root)[1], learnings.locations(self.root)[1],
                   events.locations(self.root)[1])}
        self.approved()
        after = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in before}
        self.assertEqual(before, after)


class Integrity(CardCase):
    def test_a_modified_or_deleted_entry_is_refused_by_the_store_itself(self):
        self.approved()
        with closing(sqlite3.connect(self.store_db, isolation_level=None)) as connection:
            for statement in ("UPDATE entries SET payload='{}'", "DELETE FROM entries", "DELETE FROM metadata"):
                with self.subTest(statement=statement), self.assertRaisesRegex(sqlite3.DatabaseError, "append-only"):
                    connection.execute(statement)

    def test_tampering_and_a_foreign_contract_are_detected(self):
        self.approved()
        self.tamper("DROP TRIGGER immutable_entries_update", "UPDATE entries SET payload_hash='0'")
        with self.assertRaises(ReviewError):
            cards.status(self.root)

    def test_a_missing_store_is_reported_not_created_by_a_read(self):
        self.store_db.unlink()
        self.assertIsNone(cards.read(self.root))
        with self.assertRaisesRegex(ReviewError, "run init first"):
            cards.status(self.root)

    def test_init_never_overwrites_history(self):
        with self.assertRaisesRegex(ReviewError, "already exists"):
            cards.initialize(self.root)

    def test_schema_snapshot_is_current(self):
        done = subprocess.run([sys.executable, "-m", "tools.schemas.export_schemas", "--check"], cwd=ROOT,
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(cards.DDL.strip(), (ROOT / "tools/schemas/cards.sql").read_text())


class Backups(CardCase):
    def test_backup_verify_and_restore_round_trip(self):
        self.approved()
        snapshot = cards.backup(self.root)["snapshot"]
        self.assertEqual(cards.verified_snapshot(Path(snapshot))["cards"], 1)
        state = cards.status(self.root)["state_token"]
        self.propose(question="Another question about logs?")
        with self.assertRaisesRegex(ReviewError, "expected-state"):
            cards.restore(self.root, Path(snapshot))
        cards.restore(self.root, Path(snapshot), cards.status(self.root)["state_token"])
        self.assertEqual(cards.status(self.root)["state_token"], state)

    def test_tools_backups_and_store_audit_cover_the_store_and_skip_it_when_never_initialized(self):
        self.approved()

        def run(*args):
            done = subprocess.run([sys.executable, "-m", "tools.backups", "--root", str(self.root), *args],
                                  cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            return json.loads(done.stdout)
        self.assertEqual(run("status")["answer-cards"]["snapshots"], 1)
        self.assertEqual(set(run("prune", "--store", "answer-cards")), {"command", "answer-cards"})
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = store_audit.main(["--root", str(self.root)])
        stores = {s["store"]: s for s in json.loads(out.getvalue())["stores"]}
        self.assertEqual((code, stores["answer-cards"]["ok"], stores["answer-cards"]["entries"]), (0, True, 2))
        self.tamper("DROP TRIGGER immutable_metadata_update", "UPDATE metadata SET value='x' WHERE key='authority'")
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = store_audit.main(["--root", str(self.root), "--no-backups"])
        stores = {s["store"]: s for s in json.loads(out.getvalue())["stores"]}
        self.assertEqual((code, stores["answer-cards"]["ok"], stores["catalog"]["ok"]), (1, False, True))
        self.store_db.unlink()
        self.assertNotIn("answer-cards", run("status"))


class CommandLine(CardCase):
    def test_operator_lifecycle_and_the_reader_command(self):
        done = self.cli("propose", "--question", QUESTION, "--answer", ANSWER, "--claim",
                        json.dumps({"locator": LOCATOR, "quote": QUOTE}),
                        "--actor", "operator-1", "--request-id", "req-cli-1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn(ANSWER, done.stdout)  # a write receipt carries identifiers, not text
        [card_id] = json.loads(done.stdout)["entry_ids"]
        self.assertEqual(json.loads(self.cli("list", "--status", "proposed").stdout)["count"], 1)
        done = self.cli("approve", card_id, "--reason", "Checked.", "--actor", "operator-2",
                        "--request-id", "req-cli-2")
        self.assertEqual(done.returncode, 0, done.stderr)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--root", str(self.root), "match-cards", "how long are backups kept"]), 0)
        self.assertEqual(json.loads(out.getvalue())["matches"][0]["card_id"], card_id)
        done = self.cli("retire", card_id, "--reason", "Superseded.", "--actor", "operator-2",
                        "--request-id", "req-cli-3")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(self.cli("list", "--status", "retired").stdout)["count"], 1)
        status = json.loads(self.cli("status").stdout)
        self.assertEqual((status["cards"], status["entries"]), (1, 3))
        snapshot = json.loads(self.cli("backup").stdout)["snapshot"]
        self.assertEqual(json.loads(self.cli("verify-backup", snapshot).stdout)["cards"], 1)

    def test_propose_from_an_accepted_learning(self):
        [learning_id] = learnings.append(self.root, [{
            "kind": "finding", "summary": ANSWER, "basis": "reported"}], "agent:pi", "req-l1")["entry_ids"]
        learnings.append(self.root, [{"learning_id": learning_id, "disposition": "accepted", "reason": "Seen."}],
                         "operator-1", "req-l2")
        done = self.cli("propose", "--from-learning", learning_id, "--question", QUESTION, "--claim",
                        json.dumps({"locator": LOCATOR, "quote": QUOTE}),
                        "--actor", "operator-1", "--request-id", "req-cli-1")
        self.assertEqual(done.returncode, 0, done.stderr)
        [card_id] = json.loads(done.stdout)["entry_ids"]
        card = cards.read(self.root).by_id[card_id]
        self.assertEqual((card["answer"], card["learning_id"]), (ANSWER, learning_id))
        missing = self.cli("propose", "--claim", json.dumps({"locator": LOCATOR, "quote": QUOTE}),
                           "--actor", "operator-1", "--request-id", "req-cli-2")
        self.assertEqual(missing.returncode, 1)
        self.assertNotIn("Traceback", missing.stderr)

    def test_a_budget_too_small_for_the_receipt_is_refused_before_anything_is_written(self):
        before = cards.status(self.root)["state_token"]
        done = self.cli("--max-chars", "100", "propose", "--question", QUESTION, "--answer", ANSWER,
                        "--claim", json.dumps({"locator": LOCATOR, "quote": QUOTE}),
                        "--actor", "o", "--request-id", "req-cli-1")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(cards.status(self.root)["state_token"], before)

    def test_initialize_creates_the_empty_store_and_leaves_an_existing_one_alone(self):
        with tempfile.TemporaryDirectory() as directory:
            kit = Path(directory) / "kit"
            clone_release(kit)
            for _ in range(2):
                done = subprocess.run([sys.executable, str(kit / "tools/initialize.py")],
                                      capture_output=True, text=True, stdin=subprocess.DEVNULL)
                self.assertEqual(done.returncode, 0, done.stderr)
            status = subprocess.run([sys.executable, "-m", "tools.review_events.cards", "--root", str(kit),
                                     "status"], cwd=kit, capture_output=True, text=True)
            self.assertEqual(status.returncode, 0, status.stderr)
            self.assertEqual(json.loads(status.stdout)["entries"], 0)


if __name__ == "__main__":
    import unittest
    unittest.main()
