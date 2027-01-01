"""Open questions at read time: shown beside the cited text on get, get_many, search and Silver reads."""

from contextlib import closing
import json

from tests import test_silver_projection as silver_base
from tests.test_questions import CLAIM, LOCATOR, Case
from tools.context_index.context_index import IndexError_
from tools.context_index import cli, context_index as index, packets, silver_queries as queries
from tools.review_events import questions


class Overlay(Case):
    def get(self, locator=LOCATOR, **options):
        with closing(index.readonly(self.db)) as connection:
            config = index.load_manifest(self.manifest, self.root)[0]
            return packets.packet(connection, config, locator, 30000, root=self.root, **options)

    def search(self, query, low="include"):
        with closing(index.readonly(self.db)) as connection:
            return index.search(connection, query, 10, None, root=self.root, low_confidence=low)

    def marked(self, packet):
        return packet["pieces"][0].get("open_questions", [])  # the requested section; later pieces are context

    def test_get_shows_an_open_question_beside_the_text_without_hiding_or_lowering_it(self):
        self.ask(task_ref="kata-1")
        packet = self.get()
        [shown] = self.marked(packet)
        self.assertEqual((shown["origin"], shown["status"], shown["task_ref"]), ("open-question", "open", "kata-1"))
        self.assertEqual(shown["question"], {"untrusted_text": "Which retention period governs?"})
        self.assertEqual(shown["options"][0], {"untrusted_text": "30 days"})
        self.assertIn(CLAIM, packet["pieces"][0]["text"])
        self.assertEqual(packet["pieces"][0]["confidence"]["level"], "normal")

    def test_a_question_citing_two_claims_in_one_piece_is_listed_once(self):
        self.ask(citations=[self.claim(), self.claim("Logs are reviewed weekly")])
        self.assertEqual(len(self.marked(self.get())), 1)

    def test_only_active_questions_are_shown_and_an_answer_removes_the_mark(self):
        first = self.ask()["entry_ids"][0]
        self.move(first, "deferred")
        self.assertEqual([q["status"] for q in self.marked(self.get())], ["deferred"])
        self.move(first, "withdrawn")
        self.assertEqual(self.marked(self.get()), [])

    def test_an_unrelated_section_is_not_marked(self):
        self.ask(citations=[self.claim()])
        self.assertEqual(self.marked(self.get(LOCATOR + "/exceptions")), [])

    def test_search_flags_the_hit_with_identifiers_only_and_get_many_shows_the_question(self):
        question = self.ask()["entry_ids"][0]
        hits = self.search("Backups")["hits"]
        self.assertEqual(hits[0]["open_questions"]["active"], [question])
        self.assertNotIn("Which retention", json.dumps(hits[0]))
        with closing(index.readonly(self.db)) as connection:
            config, checksum = index.load_manifest(self.manifest, self.root)
            many = packets.packet_many(connection, config, [LOCATOR], 30000, root=self.root)
        self.assertIn("open_questions", json.dumps(many))

    def test_status_counts_active_questions_and_a_missing_store_changes_nothing(self):
        self.ask()
        with closing(index.readonly(self.db)) as connection:
            summary = cli.questions.summary(connection, questions.read(self.root))
        self.assertEqual((summary["active"], summary["by_status"]["open"]), (1, 1))
        self.db_path.unlink()
        self.assertEqual(self.marked(self.get()), [])


class SilverOverlay(silver_base.SilverCase):
    def test_silver_nodes_carry_the_pending_question_live_without_a_rebuild(self):
        self.project_process()
        actor = self.by_name("domain_entities")["Billing clerk"]
        questions.initialize(self.root)
        state = questions.status(self.root)["state_token"]
        made = questions.append(self.root, [{
            "question": "Who reissues invoices?", "options": ["Billing clerk", "Finance"],
            "citations": [{"locator": actor["locator"], "claim": "Actor: Billing clerk",
                           "source_hash": actor["source_hash"]}]}], "agent:pi", "req-s1", state)
        with self.serving() as (target, currency):
            rows = queries.context(target, currency, text="Billing clerk")["rows"]
            shown = rows[0]["node"]
            self.assertEqual(shown["open_questions"]["ids"], made["entry_ids"])
            self.assertEqual(shown["confidence"]["level"], "normal")
            for row in queries.context(target, currency, text="e", kind="actor")["rows"]:
                if row["node"]["name"] != "Billing clerk":
                    self.assertNotIn("open_questions", row["node"])
            state = queries.context(target, currency, text="Invoice reissue")["state_token"]
        questions.append(self.root, [{"question_id": made["entry_ids"][0], "status": "withdrawn",
                                      "reason": "No longer needed."}], "operator-1", "req-s2")
        with self.serving() as (target, currency):  # a change to the questions refuses a continued read
            with self.assertRaisesRegex(IndexError_, "changed since that page"):
                queries.context(target, currency, text="Invoice reissue", after="x", expected_state=state)
