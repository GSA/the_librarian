"""Freshness-bound Silver projection (Kata fqr3). Every value is synthetic."""
import contextlib
import json
import sqlite3
import unittest

from tests import evidence_fixtures as fx
from tests.test_intake_evidence import EvidenceCase, INDEX, MANIFEST
from tools.context_index import confidence, context_index as index, silver, silver_records as records
from tools.context_index.context_index import IndexError_
from tools.review_events import corrections, learnings

PROCESS_DOC = """# Invoice reissue

Process: Invoice reissue
Actor: Billing clerk
System: invoice-service
Governed by: Retention policy section 4
Depends on: Payment settlement
Uses CI: invoice-service

Free text mentioning Payment settlement without a label creates nothing.

Process: Payment settlement
External feed: Bank statement file
"""


def work_events():
    return [
        fx.jira_event(1, 1, "EX-101", "Open", "2027-01-05T09:00:00Z"),
        fx.servicenow_event(2, 2, "incident", "inc0001",
                            {"number": "INC0010001", "short_description": "Invoice export fails nightly",
                             "state": "2", "cmdb_ci": "ci0001"}, "2027-01-06T09:00:00Z"),
        *fx.cmdb_events(),
        fx.servicenow_event(12, 42, "cmdb_ci", "ci0002",
                            {"name": "payment-gateway", "sys_class_name": "cmdb_ci_appl",
                             "operational_status": "1"}, "2027-01-10T08:10:00Z"),
    ]


class RecordTests(unittest.TestCase):
    def test_a_collector_ticket_is_read_by_its_description_text_and_comment_bodies(self):
        ticket = fx.ticket("EX-7", "Open", "Title", "Intro.\nAffects CI: invoice-service, payment-gateway\n",
                           "2027-01-01T00:00:00Z", comments=["Seen again.\n**CI**: ledger-db"]).decode()
        found = records.structured(ticket)[1]
        self.assertEqual(found["ci_refs"], ["invoice-service", "payment-gateway", "ledger-db"])
        self.assertIn("Intro.", found["body"])
        legacy = json.dumps({"key": "EX-8", "summary": "S", "status": "Open", "description": "CI: svc-a"})
        self.assertEqual(records.structured(legacy)[1]["ci_refs"], ["svc-a"])

    def test_affects_ci_inside_code_or_unlabelled_text_is_not_a_reference(self):
        body = "```\nAffects CI: hidden\n```\nThe CI: is described elsewhere? No label here\n"
        self.assertEqual(records.ci_references(body), [])


    def test_structured_records_read_their_own_fields(self):
        ticket = fx.ticket("EX-1", "Open", "Title", "Body", "2027-01-01T00:00:00Z").decode()
        self.assertEqual(records.structured(ticket)[0], "work_item")
        self.assertEqual(records.structured(ticket)[1]["ref"], "EX-1")
        self.assertIsNone(records.structured("# not json"))
        self.assertIsNone(records.structured('{"unrelated": 1}'))
        self.assertIsNone(records.structured("[1]"))

    def test_only_labelled_lines_are_statements(self):
        self.assertEqual(records.statement("- **Process**: Order intake."), ("process", "Order intake"))
        self.assertEqual(records.statement("Governed by: Policy 7"), ("governed by", "Policy 7"))
        self.assertIsNone(records.statement("The process is described elsewhere"))
        self.assertIsNone(records.statement("Actor: " + "x" * 300))

    def test_dependency_direction(self):
        self.assertEqual(records.relation_edge("Depends on::Used by"), "parent-to-child")
        self.assertEqual(records.relation_edge("Used by::Depends on"), "child-to-parent")
        self.assertIsNone(records.relation_edge("Runs on::Runs"))


class SilverCase(EvidenceCase):
    def setUp(self):
        super().setUp()
        self.silver = silver.location(self.root / INDEX)

    def project(self, events=None, prose=None):
        self.stage(events if events is not None else work_events())
        self.qualify()
        return self.build_silver()

    def build_silver(self):
        manifest = self.root / MANIFEST
        config, checksum = index.load_manifest(manifest, self.root)
        return silver.build(self.root, manifest, self.root / INDEX, config, checksum)

    @contextlib.contextmanager
    def reading(self):
        manifest = self.root / MANIFEST
        config, checksum = index.load_manifest(manifest, self.root)
        with silver.open_projection(self.root, manifest, self.root / INDEX, config, checksum) as (_, target, _c):
            yield target

    @contextlib.contextmanager
    def reading_with(self, config, checksum):
        """``open_projection`` for a manifest read earlier (before an instance policy changed under it)."""
        manifest = self.root / MANIFEST
        with silver.open_projection(self.root, manifest, self.root / INDEX, config, checksum) as (_, target, _c):
            yield target

    @contextlib.contextmanager
    def serving(self):
        """``(projection, currency)`` as the CLI reads it: the last published projection and what it lags."""
        manifest = self.root / MANIFEST
        config, checksum = index.load_manifest(manifest, self.root)
        with silver.open_projection(self.root, manifest, self.root / INDEX, config, checksum) as (_, target, currency):
            yield target, currency

    def rows(self, sql, *args):
        with contextlib.closing(sqlite3.connect(self.silver)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(sql, args)]

    def project_process(self):
        return self.project([*work_events(), process_event()])

    def by_name(self, table):
        return {r["name"]: r for r in self.rows(f"SELECT * FROM {table}")}

    def dump(self):
        with contextlib.closing(sqlite3.connect(self.silver)) as db:
            return "\n".join(db.iterdump())


class ProjectionTests(SilverCase):
    def test_work_items_and_cmdb_are_normalized_with_evidence(self):
        result = self.project()
        self.assertEqual((result["work_items"], result["cmdb_items"], result["cmdb_relationships"]), (2, 2, 1))
        items = {row["ref"]: row for row in self.rows("SELECT * FROM work_items")}
        self.assertEqual(items["EX-101"]["status"], "Open")
        self.assertEqual(items["INC0010001"]["system"], "servicenow")
        self.assertEqual(items["EX-101"]["scan_completeness"], "complete")
        self.assertEqual(items["EX-101"]["upstream_effective_at"], "2027-01-05T09:00:00Z")
        cmdb = {row["name"]: row for row in self.rows("SELECT * FROM cmdb_items")}
        self.assertEqual(cmdb["invoice-service"]["sys_class_name"], "cmdb_ci_appl")
        relationship = self.rows("SELECT * FROM cmdb_relationships")[0]
        self.assertEqual((relationship["parent_item_id"], relationship["child_item_id"]),
                         (cmdb["invoice-service"]["id"], cmdb["payment-gateway"]["id"]))
        for table in ("work_items", "cmdb_items", "cmdb_relationships"):
            for row in self.rows(f"SELECT * FROM {table}"):
                self.assertRegex(row["locator"], r"^.+/extraction\.json#line-\d+$")
                self.assertEqual(json.loads(row["confidence"])["level"], "normal")
                self.assertTrue(self.rows("SELECT 1 FROM evidence WHERE owner_id=? AND locator=?",
                                          row["id"], row["locator"]))

    def test_typed_edges_are_cited_to_locators_the_index_holds(self):
        self.project()
        edges = {(r["edge_type"], r["from_id"], r["to_id"]): r for r in self.rows("SELECT * FROM ontology_edges")}
        types = sorted({key[0] for key in edges})
        self.assertEqual(types, ["depends_on", "references_ci"])
        with contextlib.closing(index.readonly(self.root / INDEX)) as db:
            for row in edges.values():
                self.assertIsNotNone(db.execute("SELECT 1 FROM aliases WHERE locator=?", (row["locator"],)).fetchone())
        service = next(r for r in self.rows("SELECT * FROM cmdb_items") if r["name"] == "invoice-service")
        gateway = next(r for r in self.rows("SELECT * FROM cmdb_items") if r["name"] == "payment-gateway")
        self.assertIn(("depends_on", service["id"], gateway["id"]), edges)
        incident = next(r for r in self.rows("SELECT * FROM work_items") if r["ref"] == "INC0010001")
        self.assertIn(("references_ci", incident["id"], service["id"]), edges)

    def test_a_jira_ticket_names_its_cis_on_an_affects_ci_line_and_gets_references_ci_edges(self):
        events = [*work_events(), fx.jira_event(
            40, 90, "EX-500", "Open", "2027-01-18T09:00:00Z", description="Export fails.\nAffects CI: invoice-service\n",
            comments=["Seen again.\nCI: payment-gateway, missing-ci"])]
        result = self.project(events)
        ticket = next(r for r in self.rows("SELECT * FROM work_items") if r["ref"] == "EX-500")
        cmdb = {r["name"]: r["id"] for r in self.rows("SELECT * FROM cmdb_items")}
        edges = {(e["from_id"], e["to_id"]) for e in self.rows("SELECT * FROM ontology_edges")
                 if e["edge_type"] == "references_ci"}
        self.assertTrue({(ticket["id"], cmdb["invoice-service"]), (ticket["id"], cmdb["payment-gateway"])} <= edges)
        self.assertEqual(result["unresolved_references"], 1)  # missing-ci, never guessed
        self.assertEqual(ticket["ci_refs"], "invoice-service; payment-gateway; missing-ci")

    def test_an_open_correction_on_one_of_several_evidence_lines_is_never_hidden_by_a_normal_one(self):
        normal = {"locator": "a#line-1", "confidence": confidence.label(), "correction_status": "none"}
        opened = {"locator": "a#line-2", "correction_status": "open",
                  "confidence": confidence.label([confidence.reason("open-correction", ["cor-1 dispute"])])}
        label = silver.merged([normal, opened])
        self.assertEqual((label["level"], [r["code"] for r in label["reasons"]]), ("low", ["open-correction"]))
        self.assertEqual(silver.merged([normal, normal]), confidence.label())
        self.assertEqual(silver.correction_of([normal, opened]), "open")

    def test_an_unmatched_ci_reference_is_never_guessed(self):
        events = work_events()
        events[1] = fx.servicenow_event(2, 2, "incident", "inc0001",
                                        {"number": "INC0010001", "short_description": "x", "state": "2",
                                         "cmdb_ci": "nowhere"}, "2027-01-06T09:00:00Z")
        result = self.project(events)
        self.assertEqual(result["unresolved_references"], 1)
        self.assertEqual([r for r in self.rows("SELECT * FROM ontology_edges") if r["edge_type"] == "references_ci"], [])

    def test_a_partial_scan_propagates_low_confidence_to_the_row_and_its_edge(self):
        events = work_events()
        events[1] = fx.servicenow_event(2, 2, "incident", "inc0001",
                                        {"number": "INC0010001", "short_description": "Invoice export fails",
                                         "state": "2", "cmdb_ci": "ci0001"}, "2027-01-06T09:00:00Z", complete=False)
        self.project(events)
        row = next(r for r in self.rows("SELECT * FROM work_items") if r["ref"] == "INC0010001")
        label = json.loads(row["confidence"])
        self.assertEqual((label["level"], [r["code"] for r in label["reasons"]]), ("low", ["partial-scan"]))
        self.assertEqual(row["scan_completeness"], "partial")
        edge = next(r for r in self.rows("SELECT * FROM ontology_edges") if r["edge_type"] == "references_ci")
        self.assertEqual(json.loads(edge["confidence"])["level"], "low")

    def test_a_newer_revision_replaces_the_older_one_and_keeps_history(self):
        self.stage([fx.jira_event(1, 1, "EX-101", "Open", "2027-01-05T09:00:00Z")])
        self.qualify()
        first = self.selected()[0]["receipt_id"]
        self.stage([fx.jira_event(2, 5, "EX-101", "Done", "2027-01-08T09:00:00Z", correction_of=1)])
        self.qualify()
        self.build_silver()
        items = self.rows("SELECT * FROM work_items")
        self.assertEqual([(r["ref"], r["status"]) for r in items], [("EX-101", "Done")])
        history = {r["receipt_id"]: r for r in self.rows("SELECT * FROM work_item_revisions")}
        self.assertEqual(history[first]["state"], "superseded")
        self.assertEqual(history[items[0]["receipt_id"]]["state"], "current")
        self.assertEqual(history[first]["superseded_by_receipt"], items[0]["receipt_id"])
        self.assertEqual([r["edge_type"] for r in self.rows("SELECT * FROM ontology_edges")], ["supersedes"])


def process_event(seq=20, number=70, doc=PROCESS_DOC):
    return fx.servicenow_event(seq, number, "kb_knowledge", "kb0100",
                               {"number": "KB0000100", "short_description": "Invoice reissue process",
                                "workflow_state": "published"}, "2027-01-12T09:00:00Z", markdown=doc)


class OntologyTests(SilverCase):
    def edge_names(self):
        names = {}
        for row in self.rows("SELECT * FROM ontology_edges"):
            names.setdefault(row["edge_type"], []).append(row)
        return names

    def test_labelled_statements_become_cited_processes_entities_and_edges(self):
        result = self.project_process()
        processes, entities = self.by_name("business_processes"), self.by_name("domain_entities")
        self.assertEqual(sorted(processes), ["Invoice reissue", "Payment settlement"])
        self.assertEqual({n: e["kind"] for n, e in entities.items()},
                         {"Billing clerk": "actor", "invoice-service": "system",
                          "Retention policy section 4": "rule", "Bank statement file": "external_feed"})
        edges = self.edge_names()
        reissue, settlement = processes["Invoice reissue"]["id"], processes["Payment settlement"]["id"]
        self.assertEqual({(e["from_id"], e["to_id"]) for e in edges["governed_by"]},
                         {(reissue, entities["Retention policy section 4"]["id"])})
        self.assertEqual({e["from_id"] for e in edges["participates_in"]},
                         {entities["Billing clerk"]["id"], entities["invoice-service"]["id"],
                          entities["Bank statement file"]["id"]})
        self.assertIn((reissue, settlement), {(e["from_id"], e["to_id"]) for e in edges["depends_on"]})
        cmdb = {r["name"]: r["id"] for r in self.rows("SELECT * FROM cmdb_items")}
        self.assertIn((reissue, cmdb["invoice-service"]),
                      {(e["from_id"], e["to_id"]) for e in edges["references_ci"]})
        # Every node and edge cites a line of the selected document that really holds its statement.
        cited_records = {r["locator"] for t in ("work_items", "cmdb_relationships") for r in self.rows(f"SELECT * FROM {t}")}
        with contextlib.closing(index.readonly(self.root / INDEX)) as db:
            for table in ("business_processes", "domain_entities", "ontology_edges"):
                for row in self.rows(f"SELECT * FROM {table}"):
                    section = db.execute("SELECT s.text FROM aliases a JOIN sections s ON s.id=a.section_id "
                                         "WHERE a.locator=?", (row["locator"],)).fetchone()
                    self.assertIsNotNone(section)
                    record = json.loads(section["text"].strip().rstrip(","))  # the cited extraction line
                    # An edge between structured records cites the record's own JSON line instead.
                    self.assertTrue(records.statement(record["text"]) or row["locator"] in cited_records,
                                    row["locator"])
        self.assertEqual(result["unresolved_references"], 0)

    def test_unlabelled_prose_creates_nothing(self):
        self.project([*work_events(), process_event(doc="# Notes\n\nThe invoice process uses a billing clerk.\n")])
        self.assertEqual(self.rows("SELECT * FROM business_processes"), [])
        self.assertEqual(self.rows("SELECT * FROM domain_entities"), [])

    def test_an_unresolved_dependency_is_counted_not_invented(self):
        result = self.project([*work_events(), process_event(doc="Process: Order intake\nDepends on: Nothing known\n")])
        self.assertEqual(result["unresolved_references"], 1)
        self.assertEqual(self.rows("SELECT * FROM ontology_edges WHERE edge_type='depends_on'")
                         and [r for r in self.rows("SELECT * FROM ontology_edges") if r["to_id"].startswith("bp-")], [])

    def test_an_open_correction_on_a_statement_marks_that_node_and_its_edge(self):
        self.project_process()
        corrections.initialize(self.root)
        actor = self.by_name("domain_entities")["Billing clerk"]
        state = corrections.status(self.root)["state_token"]
        corrections.append(self.root, [{
            "kind": "dispute", "locator": actor["locator"], "claim": "Actor: Billing clerk",
            "summary": "Billing clerks no longer reissue invoices.",
            "source": {"type": "question", "question": "Who reissues?", "answer": "Finance operations.",
                       "answered_by": "owner", "answered_on": "2024-05-01"}}], "tester", "req-c2", state)
        self.build_silver()
        actor = self.by_name("domain_entities")["Billing clerk"]
        self.assertEqual(actor["correction_status"], "open")
        self.assertEqual(json.loads(actor["confidence"])["level"], "low")
        edge = next(e for e in self.rows("SELECT * FROM ontology_edges") if e["from_id"] == actor["id"])
        self.assertEqual(edge["correction_status"], "open")
        others = [e for e in self.rows("SELECT * FROM ontology_edges") if e["from_id"] != actor["id"]]
        self.assertTrue(others and all(e["correction_status"] == "none" for e in others))

    def test_only_accepted_learnings_with_indexed_citations_add_low_confidence_facts(self):
        self.project_process()
        reissue = self.by_name("business_processes")["Invoice reissue"]
        learnings.initialize(self.root)
        cite = {"type": "corpus", "locator": reissue["locator"], "receipt_id": None, "ref": None}
        drafts = [{"kind": "finding", "summary": "Actor: Finance supervisor", "detail": None, "basis": "observed",
                   "scope": "Invoice reissue", "citations": [cite], "tags": [], "task_ref": None, "session_ref": None},
                  {"kind": "finding", "summary": "Actor: Unreviewed person", "detail": None, "basis": "observed",
                   "scope": "Invoice reissue", "citations": [cite], "tags": [], "task_ref": None, "session_ref": None}]
        learnings.append(self.root, drafts, "agent", "req-l1", learnings.read(self.root).state["state_token"])
        first = learnings.read(self.root).learnings[0]["learning_id"]
        learnings.append(self.root, [{"learning_id": first, "disposition": "accepted", "reason": "Confirmed.",
                                      "superseded_by": None}], "operator", "req-l2",
                         learnings.read(self.root).state["state_token"])
        self.build_silver()
        entities = self.by_name("domain_entities")
        self.assertNotIn("Unreviewed person", entities)
        supervisor = entities["Finance supervisor"]
        label = json.loads(supervisor["confidence"])
        self.assertEqual((label["level"], [r["code"] for r in label["reasons"]]), ("low", ["agent-generated"]))
        edge = next(e for e in self.rows("SELECT * FROM ontology_edges") if e["from_id"] == supervisor["id"])
        self.assertEqual((edge["edge_type"], edge["to_id"]), ("participates_in", reissue["id"]))

    def test_a_ci_name_shared_by_two_items_is_unresolved_not_guessed(self):
        twin = fx.servicenow_event(21, 71, "cmdb_ci", "ci0009", {"name": "invoice-service",
                                   "sys_class_name": "cmdb_ci_appl", "operational_status": "1"},
                                   "2027-01-11T08:00:00Z")
        result = self.project([*work_events(), process_event(), twin])
        self.assertEqual(result["cmdb_items"], 3)
        reissue = self.by_name("business_processes")["Invoice reissue"]["id"]
        self.assertEqual([e for e in self.rows("SELECT * FROM ontology_edges")
                          if e["edge_type"] == "references_ci" and e["from_id"] == reissue], [])
        self.assertGreaterEqual(result["unresolved_references"], 1)

    def test_a_learning_keeps_every_indexed_citation_and_its_attribution(self):
        self.project_process()
        reissue = self.by_name("business_processes")["Invoice reissue"]
        settlement = self.by_name("business_processes")["Payment settlement"]
        learnings.initialize(self.root)
        outside = {"type": "corpus", "locator": "data/extractions/.local/D99/" + "0" * 64 + "/extraction.json#line-1",
                   "receipt_id": None, "ref": None}
        cites = [outside, {"type": "corpus", "locator": reissue["locator"], "receipt_id": None, "ref": None},
                 {"type": "corpus", "locator": settlement["locator"], "receipt_id": None, "ref": None}]
        learnings.append(self.root, [{"kind": "finding", "summary": "Actor: Finance supervisor", "detail": None,
                                      "basis": "observed", "scope": "Invoice reissue", "citations": cites, "tags": [],
                                      "task_ref": None, "session_ref": None}], "agent", "req-l3",
                         learnings.read(self.root).state["state_token"])
        record = learnings.read(self.root).learnings[0]
        learnings.append(self.root, [{"learning_id": record["learning_id"], "disposition": "accepted",
                                      "reason": "Confirmed.", "superseded_by": None}], "operator", "req-l4",
                         learnings.read(self.root).state["state_token"])
        self.build_silver()
        supervisor = self.by_name("domain_entities")["Finance supervisor"]
        self.assertIn(supervisor["locator"], {reissue["locator"], settlement["locator"]})
        with self.reading() as target:
            shown = silver.query(target, "domain_entities", text="Finance supervisor")["rows"][0]
        self.assertEqual({e["locator"] for e in shown["evidence"]}, {reissue["locator"], settlement["locator"]})
        self.assertEqual({e["attribution"]["learning_id"] for e in shown["evidence"]}, {record["learning_id"]})
        self.assertEqual(shown["evidence"][0]["attribution"]["actor"], "agent")
        self.assertEqual(shown["edges"][0]["evidence"][0]["attribution"]["summary"], "Actor: Finance supervisor")

    def test_a_fence_closes_only_on_a_matching_delimiter(self):
        doc = ("Process: Outside\n````\n```\nProcess: In four-backtick code\n```\n````\n"
               "~~~\nActor: In tilde code\n```\nActor: Still tilde code\n~~~\nActor: After code\n")
        self.project([*work_events(), process_event(doc=doc)])
        self.assertEqual(sorted(self.by_name("business_processes")), ["Outside"])
        self.assertEqual(sorted(self.by_name("domain_entities")), ["After code"])
        self.assertEqual(records.fenced_lines([(1, "```py\n"), (2, "x\n"), (3, "```\n"), (4, "y\n")]), {1, 2, 3})

    def test_two_instances_with_the_same_numbers_and_sys_ids_stay_separate(self):
        other = "https://other.example.invalid"

        def ci(seq, number, instance, name):
            return fx.servicenow_event(seq, number, "cmdb_ci", "ci0001", {"name": name, "sys_class_name": "cmdb_ci_appl",
                                       "operational_status": "1"}, "2027-01-10T08:00:00Z", instance=instance)

        def incident(seq, number, instance, title):
            return fx.servicenow_event(seq, number, "incident", "inc0001", {"number": "INC0010001",
                                       "short_description": title, "state": "2", "cmdb_ci": "ci0001"},
                                       "2027-01-06T09:00:00Z", instance=instance)
        result = self.project([ci(1, 1, fx.INSTANCE, "ledger-a"), ci(2, 2, other, "ledger-b"),
                               incident(3, 3, fx.INSTANCE, "Fails in A"), incident(4, 4, other, "Fails in B")])
        self.assertEqual((result["work_items"], result["cmdb_items"]), (2, 2))
        self.assertEqual(sorted(r["instance"] for r in self.rows("SELECT * FROM cmdb_items")),
                         sorted([fx.INSTANCE, other]))
        items = {r["name"]: r["id"] for r in self.rows("SELECT * FROM cmdb_items")}
        work = {r["title"]: r["id"] for r in self.rows("SELECT * FROM work_items")}
        self.assertEqual({(e["from_id"], e["to_id"]) for e in self.rows("SELECT * FROM ontology_edges")},
                         {(work["Fails in A"], items["ledger-a"]), (work["Fails in B"], items["ledger-b"])})

    def test_the_cli_status_and_query_read_the_fresh_projection(self):
        import io
        from unittest import mock
        self.project_process()
        out = io.StringIO()
        common = ["--root", str(self.root), "--manifest", str(self.root / MANIFEST)]
        with mock.patch("sys.stdout", out):
            self.assertEqual(silver.main([*common, "query", "--table", "business_processes", "--text", "settlement"]), 0)
        result = json.loads(out.getvalue())
        self.assertEqual((result["matching"], result["rows"][0]["name"]), (1, "Payment settlement"))
        self.assertEqual(result["rows"][0]["edges"][0]["edge_type"], "depends_on")
        self.assertIn("never an authority", result["notice"])


class SelectionBoundaryTests(SilverCase):
    def test_a_receipt_outside_the_selection_contributes_nothing(self):
        self.stage(work_events())
        self.ingest()  # registered and extracted, never reviewed or selected
        self.stage([fx.jira_event(1, 1, "EX-101", "Open", "2027-01-05T09:00:00Z")])
        self.qualify()
        self.stage(work_events()[1:])
        self.ingest()
        self.build_silver()
        self.assertEqual([r["ref"] for r in self.rows("SELECT ref FROM work_items")], ["EX-101"])
        self.assertEqual(self.rows("SELECT * FROM cmdb_items"), [])


class FreshnessTests(SilverCase):
    def test_the_projection_is_deterministic_and_rebuilds_identically(self):
        self.project()
        first = self.dump()
        self.build_silver()
        self.assertEqual(self.dump(), first)

    def test_a_missing_projection_is_refused_and_new_documents_never_refuse_reads(self):
        self.project()
        self.silver.unlink()
        with self.assertRaisesRegex(IndexError_, "projection missing"), self.reading():
            pass
        self.build_silver()
        with self.serving() as (target, currency):
            self.assertEqual(silver.counts(target)["work_items"], 2)
            self.assertTrue(currency.summary()["projection_current"])
        # A new ticket is qualified and published to the index (the manifest and rendition identity change) but
        # not projected: reads still succeed on the old rows and report the new document as pending.
        self.stage([fx.jira_event(20, 60, "EX-202", "Open", "2027-01-20T09:00:00Z")])
        self.qualify()
        with self.serving() as (target, currency):
            result = silver.query(target, "work_items", text="EX-101", currency=currency)
            self.assertEqual([r["ref"] for r in result["rows"]], ["EX-101"])
            self.assertNotIn("behind", result["rows"][0])
            self.assertEqual(silver.query(target, "work_items", text="EX-202", currency=currency)["matching"], 0)
            summary = result["projection"]
            self.assertEqual((summary["projection_current"], summary["pending"]["documents"]), (False, 1))
            self.assertEqual(len(summary["pending"]["paths"]), 1)
            self.assertIn("index.manifest_hash", summary["metadata_differs"])
        self.build_silver()
        with self.serving() as (target, currency):
            self.assertEqual(silver.counts(target)["work_items"], 3)
            self.assertEqual(currency.summary()["pending"]["documents"], 0)

    def test_a_changed_policy_boundary_is_refused_before_any_index_rebuild(self):
        self.project()
        self.assertTrue(self.read_once()["projection_current"])
        config, checksum = index.load_manifest(self.root / MANIFEST, self.root)  # read before the policy changed
        policy_file = self.root / "config/policy.local.json"
        policy_file.write_text(json.dumps({"audience": "another-audience"}))  # the index still has the old copy
        with self.assertRaisesRegex(IndexError_, "audience, policy or corpus than this instance now has.*index.audience"), \
                self.reading_with(config, checksum):
            pass
        policy_file.write_text(json.dumps({"audience": "authorized-local"}))
        self.assertTrue(self.read_once()["projection_current"])  # restoring the boundary serves it again

    def test_a_policy_change_that_leaves_the_audience_alone_is_refused_too(self):
        self.project()
        (self.root / "config/policy.local.json").write_text(
            json.dumps({"audience": "authorized-local", "backup_retention_days": 3}))
        with self.assertRaisesRegex(IndexError_, "index.policy_hash"), self.reading():
            pass

    def read_once(self):
        with self.serving() as (target, currency):
            return currency.summary()

    def edit_manifest(self, change):
        path = self.root / MANIFEST
        value = json.loads(path.read_text())
        change(value)
        path.write_text(json.dumps(value))

    def test_a_deselection_is_reported_and_withholds_only_its_rows(self):
        self.project()
        drop = next(r for r in self.rows("SELECT * FROM work_items") if r["ref"] == "EX-101")["path"]
        self.edit_manifest(lambda m: m.update(renditions=[r for r in m["renditions"] if r["path"] != drop]))
        with self.serving() as (target, currency):
            summary = currency.summary()
            self.assertEqual((summary["projection_current"], summary["pending"]["deselected"]), (False, 1))
            self.assertEqual(summary["pending"]["deselected_paths"], [drop])
            self.assertIn("index.manifest_hash", summary["metadata_differs"])
            shown = silver.query(target, "work_items", currency=currency)
            self.assertEqual(([r["ref"] for r in shown["rows"]], shown["withheld"]), (["INC0010001"], 1))
            self.assertEqual(silver.query(target, "cmdb_items", currency=currency)["matching"], 2)

    def test_an_in_place_manifest_change_reports_not_current_without_blocking_reads(self):
        self.project()
        self.edit_manifest(lambda m: m["renditions"][0]["context"].append("documents/context.md#extra")
                           if False else m.update(context_rules={**m["context_rules"], "documents/context.md": []}))
        with self.serving() as (target, currency):
            summary = currency.summary()
            self.assertEqual((summary["projection_current"], summary["pending"]["documents"]), (False, 0))
            self.assertIn("index.manifest_hash", summary["metadata_differs"])
            shown = silver.query(target, "work_items", currency=currency)
            self.assertEqual((len(shown["rows"]), shown["withheld"]), (2, 0))

    def test_a_wholly_foreign_projection_is_still_refused(self):
        self.project()
        with contextlib.closing(sqlite3.connect(self.silver)) as db:
            db.execute("UPDATE metadata SET value='0' WHERE key='engine_fingerprint'")
            db.commit()
        with self.assertRaisesRegex(IndexError_, "built by other code"), self.reading():
            pass

    def test_a_failed_build_keeps_the_prior_projection(self):
        self.project()
        before = self.dump()
        original = silver.gather

        def broken(*args):
            raise IndexError_("simulated failure")
        silver.gather = broken
        try:
            with self.assertRaisesRegex(IndexError_, "simulated"):
                self.build_silver()
        finally:
            silver.gather = original
        self.assertEqual(self.dump(), before)
        self.assertEqual([p.name for p in self.silver.parent.glob(".*.build-*")], [])

    def test_a_claim_correction_flags_only_the_rows_it_touches_until_the_next_build(self):
        self.project()
        corrections.initialize(self.root)
        item = next(r for r in self.rows("SELECT * FROM work_items") if r["ref"] == "EX-101")
        state = corrections.status(self.root)["state_token"]
        corrections.append(self.root, [{
            "kind": "dispute", "locator": item["locator"], "claim": "EX-101",
            "summary": "The ticket key was mistyped.",
            "source": {"type": "question", "question": "Which key?", "answer": "EX-100", "answered_by": "owner",
                       "answered_on": "2024-05-01"}}], "tester", "req-c1", state)
        with self.serving() as (target, currency):  # not refused: served, the touched row is flagged
            shown = {r["ref"]: r for r in silver.query(target, "work_items", currency=currency)["rows"]}
            self.assertEqual(shown["EX-101"]["behind"], ["corrections-changed"])
            self.assertNotIn("behind", shown["INC0010001"])
            self.assertEqual(shown["EX-101"]["confidence"], {"level": "normal", "reasons": []})  # the old snapshot
        self.build_silver()
        row = next(r for r in self.rows("SELECT * FROM work_items") if r["ref"] == "EX-101")
        label = json.loads(row["confidence"])
        self.assertEqual(row["correction_status"], "open")
        self.assertIn("open-correction", [r["code"] for r in label["reasons"]])
        self.assertEqual(label["level"], "low")
        with self.serving() as (target, currency):
            shown = {r["ref"]: r for r in silver.query(target, "work_items", currency=currency)["rows"]}
            self.assertNotIn("behind", shown["EX-101"])

    def test_an_unreviewed_learning_changes_nothing_but_an_accepted_one_flags_its_cited_rows(self):
        self.project()
        item = next(r for r in self.rows("SELECT * FROM work_items") if r["ref"] == "EX-101")
        learnings.initialize(self.root)
        cite = {"type": "corpus", "locator": item["locator"], "receipt_id": None, "ref": None}
        draft = {"kind": "finding", "summary": "Process: Reopen", "detail": None, "basis": "observed",
                 "scope": None, "citations": [cite], "tags": [], "task_ref": None, "session_ref": None}
        learnings.append(self.root, [draft], "agent", "req-l9", learnings.read(self.root).state["state_token"])
        before = self.dump()
        with self.serving() as (target, currency):
            result = silver.query(target, "work_items", currency=currency)
            self.assertTrue(all("behind" not in r for r in result["rows"]))
            self.assertTrue(result["projection"]["projection_current"])  # an unreviewed learning is not Silver input
        self.build_silver()
        self.assertEqual(self.dump(), before)  # and a rebuild is byte-identical
        record = learnings.read(self.root).learnings[0]
        learnings.append(self.root, [{"learning_id": record["learning_id"], "disposition": "accepted",
                                      "reason": "Confirmed.", "superseded_by": None}], "operator", "req-l10",
                         learnings.read(self.root).state["state_token"])
        with self.serving() as (target, currency):
            shown = {r["ref"]: r for r in silver.query(target, "work_items", currency=currency)["rows"]}
            self.assertEqual(shown["EX-101"]["behind"], ["learnings-changed"])
            self.assertNotIn("behind", shown["INC0010001"])

    def accepted_learning(self, summary="Actor: Finance supervisor", scope="Invoice reissue"):
        self.project_process()
        reissue = self.by_name("business_processes")["Invoice reissue"]
        learnings.initialize(self.root)
        cite = {"type": "corpus", "locator": reissue["locator"], "receipt_id": None, "ref": None}
        learnings.append(self.root, [{"kind": "finding", "summary": summary, "detail": None, "basis": "observed",
                                      "scope": scope, "citations": [cite], "tags": [], "task_ref": None,
                                      "session_ref": None}], "agent", "req-w1",
                         learnings.read(self.root).state["state_token"])
        self.dispose(0, "accepted", "req-w2")
        self.build_silver()
        return reissue

    def dispose(self, number, disposition, request, superseded_by=None):
        record = learnings.read(self.root).learnings[number]
        learnings.append(self.root, [{"learning_id": record["learning_id"], "disposition": disposition,
                                      "reason": "Reviewed.", "superseded_by": superseded_by}], "operator", request,
                         learnings.read(self.root).state["state_token"])

    def test_rows_resting_only_on_a_learning_that_is_no_longer_accepted_are_withheld_before_a_rebuild(self):
        reissue = self.accepted_learning()
        with self.serving() as (target, currency):
            shown = silver.query(target, "domain_entities", text="Finance supervisor", currency=currency)
            self.assertEqual((shown["matching"], shown["withheld"]), (1, 0))  # accepted: served
        self.dispose(0, "rejected", "req-w3")
        with self.serving() as (target, currency):
            shown = silver.query(target, "domain_entities", text="Finance supervisor", currency=currency)
            self.assertEqual((shown["matching"], shown["withheld"]), (0, 1))
            row = silver.query(target, "business_processes", text="Invoice reissue", currency=currency)["rows"][0]
            self.assertEqual(row["id"], reissue["id"])  # the document's own statement is still served
            self.assertTrue(row["edges"])
            self.assertTrue(all(e["other"] != "Finance supervisor" for e in row["edges"]))
        self.build_silver()
        self.assertNotIn("Finance supervisor", self.by_name("domain_entities"))

    def test_a_retracted_learning_is_withheld_too(self):
        self.accepted_learning()
        self.dispose(0, "retracted", "req-w4")
        with self.serving() as (target, currency):
            self.assertEqual(silver.query(target, "domain_entities", text="Finance supervisor",
                                          currency=currency)["withheld"], 1)

    def test_a_superseded_learning_is_withheld_and_the_replacement_is_not_served_until_built(self):
        self.accepted_learning()
        learnings.append(self.root, [{"kind": "finding", "summary": "Actor: Finance lead", "detail": None,
                                      "basis": "observed", "scope": "Invoice reissue", "citations": [], "tags": [],
                                      "task_ref": None, "session_ref": None}], "agent", "req-w5",
                         learnings.read(self.root).state["state_token"])
        newer = learnings.read(self.root).learnings[1]["learning_id"]
        self.dispose(0, "superseded", "req-w6", superseded_by=newer)
        with self.serving() as (target, currency):
            self.assertEqual(silver.query(target, "domain_entities", text="Finance supervisor",
                                          currency=currency)["withheld"], 1)
            self.assertEqual(silver.query(target, "domain_entities", text="Finance lead",
                                          currency=currency)["matching"], 0)

    def test_a_row_with_other_evidence_survives_a_revoked_learning_but_is_flagged(self):
        self.accepted_learning(summary="Actor: Billing clerk")  # also stated by the document itself
        self.dispose(0, "rejected", "req-w7")
        with self.serving() as (target, currency):
            shown = silver.query(target, "domain_entities", text="Billing clerk", currency=currency)
            self.assertEqual((shown["matching"], shown["withheld"]), (1, 0))
            self.assertEqual(shown["rows"][0]["behind"], ["learnings-changed"])

    def second_learning(self):
        """A second accepted learning that states the same fact at the same cited locator (Kata dj9f, roborev 1640)."""
        reissue = self.accepted_learning()
        cite = {"type": "corpus", "locator": reissue["locator"], "receipt_id": None, "ref": None}
        learnings.append(self.root, [{"kind": "finding", "summary": "Actor: Finance supervisor", "detail": "Second report.",
                                      "basis": "reported", "scope": "Invoice reissue", "citations": [cite], "tags": [],
                                      "task_ref": None, "session_ref": None}], "agent", "req-w8",
                         learnings.read(self.root).state["state_token"])
        self.dispose(1, "accepted", "req-w9")
        self.build_silver()
        with self.reading() as target:
            shown = silver.query(target, "domain_entities", text="Finance supervisor")["rows"][0]
        self.assertEqual(sorted(a["learning_id"] for a in shown["evidence"][0]["attributions"]),
                         sorted(r["learning_id"] for r in learnings.read(self.root).learnings))
        return reissue

    def supervisor(self, currency_target):
        target, currency = currency_target
        shown = silver.query(target, "domain_entities", text="Finance supervisor", currency=currency)
        return shown, silver.query(target, "business_processes", text="Invoice reissue", currency=currency)["rows"][0]

    def test_revoking_one_of_two_learnings_that_assert_a_statement_keeps_it_until_both_are_revoked(self):
        self.second_learning()
        self.dispose(0, "rejected", "req-w10")
        with self.serving() as served:
            shown, process = self.supervisor(served)
            self.assertEqual((shown["matching"], shown["withheld"]), (1, 0))  # the second learning still supports it
            self.assertEqual(shown["rows"][0]["behind"], ["learnings-changed"])
            self.assertIn("Finance supervisor", [e["other"] for e in process["edges"]])
        self.dispose(1, "rejected", "req-w11")
        with self.serving() as served:
            shown, process = self.supervisor(served)
            self.assertEqual((shown["matching"], shown["withheld"]), (0, 1))  # no accepted support remains
            self.assertNotIn("Finance supervisor", [e["other"] for e in process["edges"]])

    def test_revoking_the_second_of_two_learnings_keeps_the_statement_too(self):
        self.second_learning()
        self.dispose(1, "retracted", "req-w12")
        with self.serving() as served:
            shown, _ = self.supervisor(served)
            self.assertEqual((shown["matching"], shown["withheld"]), (1, 0))
        self.build_silver()  # a rebuild agrees with what was served before it
        with self.serving() as served:
            shown, _ = self.supervisor(served)
            self.assertEqual((shown["matching"], shown["withheld"]), (1, 0))
            self.assertNotIn("behind", shown["rows"][0])

    def test_a_row_whose_receipt_was_superseded_is_withheld_while_the_rest_is_served(self):
        self.project()
        self.stage([fx.jira_event(30, 80, "EX-101", "Done", "2027-01-25T09:00:00Z", correction_of=1)])
        self.qualify()  # the newer revision is published to the index but the projection was not rebuilt
        with self.serving() as (target, currency):
            result = silver.query(target, "work_items", currency=currency)
            self.assertEqual([r["ref"] for r in result["rows"]], ["INC0010001"])
            self.assertEqual(result["withheld"], 1)
            self.assertEqual(silver.query(target, "cmdb_items", currency=currency)["matching"], 2)
            self.assertEqual(result["projection"]["pending"]["documents"], 1)
        self.build_silver()
        with self.serving() as (target, currency):
            shown = silver.query(target, "work_items", text="EX-101", currency=currency)["rows"]
            self.assertEqual([r["status"] for r in shown], ["Done"])


class QueryTests(SilverCase):
    def test_a_query_returns_rows_with_edges_and_evidence(self):
        self.project()
        with self.reading() as target:
            result = silver.query(target, "cmdb_items", text="invoice-service")
        row = result["rows"][0]
        self.assertEqual((result["matching"], row["name"]), (1, "invoice-service"))
        self.assertEqual({e["edge_type"] for e in row["edges"]}, {"depends_on", "references_ci"})
        self.assertTrue(all(e["evidence"] for e in row["edges"]))
        self.assertEqual(row["evidence"][0]["confidence"], {"level": "normal", "reasons": []})
        with self.assertRaises(IndexError_):
            with self.reading() as target:
                silver.query(target, "nope")


if __name__ == "__main__":
    unittest.main()
