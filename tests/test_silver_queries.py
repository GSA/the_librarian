"""Bounded Silver queries over the CLI (Kata dj9f): process context, work items and CMDB traversal. All data is synthetic."""
import contextlib
import io
import json
import unittest
from unittest import mock

from tests import evidence_fixtures as fx
from tests.silver_eval import Corpus  # noqa: a fixture, not a test case
from tests.test_intake_evidence import MANIFEST
from tests import test_silver_projection as base
from tools.context_index import context_index as index, silver, silver_queries as queries
from tools.context_index.context_index import IndexError_
from tools.review_events import learnings


def events():
    """The shared synthetic corpus plus a partial-scan Jira ticket and a later incident on the second CI."""
    return [*base.work_events(), base.process_event(),
            fx.jira_event(40, 90, "EX-500", "Open", "2027-03-01T09:00:00Z", complete=False,
                          description="Export fails.\nAffects CI: payment-gateway\n"),
            fx.servicenow_event(41, 91, "incident", "inc0002",
                                {"number": "INC0020002", "short_description": "Gateway times out", "state": "6",
                                 "cmdb_ci": "ci0002", "sys_updated_on": "2027-02-01 09:00:00"},
                                "2027-02-01T09:00:00Z")]


class QueryCase:
    """Reads of one built projection through the module API and the command line."""

    def read(self, function, **arguments):
        manifest = self.root / MANIFEST
        config, checksum = index.load_manifest(manifest, self.root)
        with silver.open_projection(self.root, manifest, self.root / silver_index(), config, checksum) as (_, target, currency):
            return function(target, currency, **arguments)

    def cli(self, *arguments):
        out = io.StringIO()
        common = ["--root", str(self.root), "--manifest", str(self.root / MANIFEST)]
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", io.StringIO()) as err:
            code = silver.main([*common, *arguments])
        return code, out.getvalue(), err.getvalue()

    def node(self, table, name):
        return next(r for r in self.rows(f"SELECT * FROM {table}") if name in (r.get("name"), r.get("ref")))

    def assertQualified(self, item):
        self.assertRegex(item["locator"], r"^.+/extraction\.json#line-\d+$")
        self.assertEqual(set(item["confidence"]), {"level", "reasons"})
        self.assertEqual(set(item["corrections"]), {"status", "open"})


def silver_index():
    from tests.test_intake_evidence import INDEX
    return INDEX


class SharedProjection(QueryCase, base.SilverCase):
    """One build serves every read-only test (a build takes seconds; the tests only read)."""
    @classmethod
    def setUpClass(cls):
        cls.fixture = Corpus()
        cls.fixture.setUp()
        cls.fixture.project(events())
        learnings.initialize(cls.fixture.root)
        process = next(r for r in cls.fixture.rows("SELECT * FROM business_processes") if r["name"] == "Invoice reissue")
        cite = {"type": "corpus", "locator": process["locator"], "receipt_id": None, "ref": None}
        learnings.append(cls.fixture.root, [{"kind": "finding", "summary": "Actor: Finance supervisor", "detail": None,
                                             "basis": "observed", "scope": "Invoice reissue", "citations": [cite],
                                             "tags": [], "task_ref": None, "session_ref": None}], "agent", "req-q1",
                         learnings.read(cls.fixture.root).state["state_token"])
        base.FreshnessTests.dispose(cls.fixture, 0, "accepted", "req-q2")
        cls.fixture.build_silver()

    @classmethod
    def tearDownClass(cls):
        cls.fixture.doCleanups()

    def setUp(self):
        self.root, self.silver = self.fixture.root, self.fixture.silver
        self.rows = self.fixture.rows


class ContextTests(SharedProjection):
    def test_a_process_returns_its_participants_rules_dependencies_and_cis_with_locators(self):
        result = self.read(queries.context, text="invoice reissue")
        row = result["rows"][0]
        self.assertEqual((result["matching"], row["node"]["name"], row["node"]["kind"]), (1, "Invoice reissue", "process"))
        found = {(r["edge"]["edge_type"], r["direction"], r["other"]["name"]) for r in row["relations"]}
        self.assertEqual(found, {("participates_in", "in", "Billing clerk"), ("participates_in", "in", "invoice-service"),
                                 ("participates_in", "in", "Finance supervisor"),
                                 ("governed_by", "out", "Retention policy section 4"),
                                 ("depends_on", "out", "Payment settlement"), ("references_ci", "out", "invoice-service")})
        self.assertQualified(row["node"])
        for relation in row["relations"]:
            self.assertQualified(relation["edge"])
            self.assertQualified(relation["other"])
        self.assertIn("projection", result)

    def test_an_agent_learning_is_marked_as_asserted_and_low_confidence(self):
        row = self.read(queries.context, text="Finance supervisor")["rows"][0]["node"]
        self.assertEqual((row["confidence"]["level"], row["confidence"]["reasons"]), ("low", ["agent-generated"]))
        self.assertEqual([a["actor"] for a in row["asserted_by"]], ["agent"])
        self.assertEqual(row["asserted_by"][0]["summary"], "Actor: Finance supervisor")

    def test_kind_and_node_filters_and_required_selector(self):
        actors = self.read(queries.context, text="e", kind="actor")
        self.assertEqual({r["node"]["name"] for r in actors["rows"]}, {"Billing clerk", "Finance supervisor"})
        one = self.node("business_processes", "Payment settlement")["id"]
        self.assertEqual([r["node"]["id"] for r in self.read(queries.context, node_id=one)["rows"]], [one])
        for bad in ({}, {"text": "x", "kind": "nonsense"}):
            with self.assertRaises(IndexError_):
                self.read(queries.context, **bad)

    def test_paging_is_pinned_to_a_state_token(self):
        first = self.read(queries.context, text="e", limit=2)
        self.assertEqual((len(first["rows"]), first["next_after"] is not None), (2, True))
        second = self.read(queries.context, text="e", limit=2, after=first["next_after"], expected_state=first["state_token"])
        self.assertEqual(second["state_token"], first["state_token"])
        self.assertFalse({r["node"]["id"] for r in first["rows"]} & {r["node"]["id"] for r in second["rows"]})
        with self.assertRaisesRegex(IndexError_, "needs --expected-state"):
            self.read(queries.context, text="e", limit=2, after=first["next_after"])
        with self.assertRaisesRegex(IndexError_, "changed since that page"):
            self.read(queries.context, text="e", limit=2, after=first["next_after"], expected_state="0" * 64)
        with self.assertRaisesRegex(IndexError_, "not an ID of this result"):
            self.read(queries.context, text="e", limit=2, after="bp-missing", expected_state=first["state_token"])
        for bad in (0, 101, True):
            with self.assertRaises(IndexError_):
                self.read(queries.context, text="e", limit=bad)


class PagingPinsNestedRows(base.SilverCase, QueryCase):
    """A continued page refuses when a node or edge shown inside an earlier page's rows changed (roborev 1746)."""

    def deselect(self, name):
        path = self.node("cmdb_items", name)["path"]
        manifest = self.root / MANIFEST
        value = json.loads(manifest.read_text())
        value["renditions"] = [r for r in value["renditions"] if r["path"] != path]
        manifest.write_text(json.dumps(value))

    def test_context_refuses_after_a_referenced_ci_is_deselected(self):
        self.project(events())
        first = self.read(queries.context, text="e", limit=1)
        self.read(queries.context, text="e", limit=1, after=first["next_after"], expected_state=first["state_token"])
        self.deselect("invoice-service")
        with self.assertRaisesRegex(IndexError_, "changed since that page"):
            self.read(queries.context, text="e", limit=1, after=first["next_after"], expected_state=first["state_token"])

    def test_graph_refuses_after_one_of_several_reaching_edges_is_withheld(self):
        self.project(events())
        service = self.node("cmdb_items", "payment-gateway")["id"]
        first = self.read(queries.graph, node_id=service, hops=2, limit=1)
        self.assertIsNotNone(first["next_after"])
        self.deselect("invoice-service")
        with self.assertRaisesRegex(IndexError_, "changed since that page"):
            self.read(queries.graph, node_id=service, hops=2, limit=1, after=first["next_after"],
                      expected_state=first["state_token"])

    def test_work_items_refuse_after_a_referenced_ci_is_deselected(self):
        self.project(events())
        first = self.read(queries.work_items, limit=1)
        self.deselect("payment-gateway")
        with self.assertRaisesRegex(IndexError_, "changed since that page"):
            self.read(queries.work_items, limit=1, after=first["next_after"], expected_state=first["state_token"])


class WorkItemTests(SharedProjection):
    def refs(self, **filters):
        return [r["ref"] for r in self.read(queries.work_items, **filters)["rows"]]

    def test_filters_by_system_status_and_window_newest_first(self):
        self.assertEqual(self.refs(), ["EX-500", "INC0020002", "INC0010001", "EX-101"])
        self.assertEqual(self.refs(system="Jira"), ["EX-500", "EX-101"])
        self.assertEqual(self.refs(status="open"), ["EX-500", "EX-101"])
        self.assertEqual(self.refs(since="2027-02-01"), ["EX-500", "INC0020002"])
        self.assertEqual(self.refs(until="2027-01-06"), ["INC0010001", "EX-101"])  # a bare date includes its whole day
        self.assertEqual(self.refs(since="2027-01-06T09:00:01Z", until="2027-02-01T09:00:00Z"), ["INC0020002"])
        for bad in ("yesterday", "2027-13-40"):
            with self.assertRaisesRegex(IndexError_, "ISO date"):
                self.read(queries.work_items, since=bad)

    def test_filters_by_component_and_by_the_process_that_uses_it(self):
        self.assertEqual(self.refs(component="invoice-service"), ["INC0010001"])
        self.assertEqual(self.refs(component="payment-gateway"), ["EX-500", "INC0020002"])
        self.assertEqual(self.refs(process="Invoice reissue"), ["INC0010001"])
        self.assertEqual(self.refs(component="payment-gateway", system="servicenow"), ["INC0020002"])
        self.assertEqual(self.refs(component="payment-gateway", process="Invoice reissue"), [])

    def test_a_filter_naming_nothing_is_reported_never_ignored(self):
        result = self.read(queries.work_items, component="no-such-ci", system="jira")
        self.assertEqual((result["rows"], result["unresolved"]), ([], ["component"]))

    def test_every_row_carries_time_confidence_and_the_cis_it_references(self):
        rows = {r["ref"]: r for r in self.read(queries.work_items)["rows"]}
        ticket = rows["EX-500"]
        self.assertEqual((ticket["confidence"]["level"], ticket["confidence"]["reasons"]), ("low", ["partial-scan"]))
        self.assertEqual((ticket["effective_at"], ticket["effective_source"]), ("2027-03-01T09:00:00Z", "upstream_effective_at"))
        self.assertEqual([r["node"]["name"] for r in ticket["references"]], ["payment-gateway"])
        self.assertQualified(ticket)
        self.assertQualified(ticket["references"][0]["edge"])
        self.assertEqual(rows["INC0010001"]["confidence"]["level"], "normal")

    def test_paging_keeps_the_filter_and_order(self):
        first = self.read(queries.work_items, limit=3)
        second = self.read(queries.work_items, limit=3, after=first["next_after"], expected_state=first["state_token"])
        self.assertEqual([r["ref"] for r in second["rows"]], ["EX-101"])
        self.assertIsNone(second["next_after"])


class GraphTests(SharedProjection):
    def reach(self, **arguments):
        result = self.read(queries.graph, **arguments)
        return {r["node"].get("ref") or r["node"]["name"]: r["distance"] for r in result["rows"]}

    def test_hops_are_bounded_and_ordered_by_distance(self):
        incident = self.node("work_items", "INC0010001")["id"]
        self.assertEqual(self.reach(node_id=incident, hops=1), {"invoice-service": 1})
        self.assertEqual(self.reach(node_id=incident, hops=2),
                         {"invoice-service": 1, "payment-gateway": 2, "Invoice reissue": 2})
        three = self.reach(node_id=incident, hops=3)
        self.assertEqual(three["Payment settlement"], 3)
        for hops in (0, 4, True):
            with self.assertRaisesRegex(IndexError_, "--hops"):
                self.read(queries.graph, node_id=incident, hops=hops)

    def test_direction_and_edge_type_filters(self):
        ci = self.node("cmdb_items", "invoice-service")["id"]
        self.assertEqual(self.reach(node_id=ci, direction="out"), {"payment-gateway": 1})
        self.assertEqual(set(self.reach(node_id=ci, direction="in")), {"INC0010001", "Invoice reissue"})
        self.assertEqual(self.reach(node_id=ci, edge_types=["references_ci"], direction="in"),
                         {"INC0010001": 1, "Invoice reissue": 1})
        with self.assertRaisesRegex(IndexError_, "Unknown edge type"):
            self.read(queries.graph, node_id=ci, edge_types=["nonsense"])

    def test_each_node_names_the_qualified_edges_that_reached_it(self):
        ci = self.node("cmdb_items", "invoice-service")["id"]
        row = next(r for r in self.read(queries.graph, node_id=ci, direction="out")["rows"])
        edge = row["reached_by"][0]
        self.assertEqual((edge["from_id"], edge["edge"]["edge_type"]), (ci, "depends_on"))
        self.assertQualified(edge["edge"])
        self.assertQualified(row["node"])

    def test_a_name_must_pick_exactly_one_live_node(self):
        with self.assertRaisesRegex(IndexError_, "matches 2 nodes; choose one with --id"):
            self.read(queries.graph, name="invoice-service")  # a CI and a system named alike
        self.assertEqual(self.reach(name="INC0010001"), {"invoice-service": 1})
        with self.assertRaisesRegex(IndexError_, "No live Silver node"):
            self.read(queries.graph, name="nothing")
        with self.assertRaisesRegex(IndexError_, "Give exactly one"):
            self.read(queries.graph)

    def test_paging_a_traversal_pins_its_start_and_depth(self):
        ci = self.node("cmdb_items", "invoice-service")["id"]
        first = self.read(queries.graph, node_id=ci, hops=3, limit=2)
        second = self.read(queries.graph, node_id=ci, hops=3, limit=2, after=first["next_after"],
                           expected_state=first["state_token"])
        self.assertFalse({r["node"]["id"] for r in first["rows"]} & {r["node"]["id"] for r in second["rows"]})
        with self.assertRaisesRegex(IndexError_, "changed since that page"):
            self.read(queries.graph, node_id=ci, hops=2, limit=2, after=first["next_after"],
                      expected_state=first["state_token"])


class CommandLineTests(SharedProjection):
    def test_each_command_prints_one_json_object_with_the_notice(self):
        for arguments, key in ((["context", "--text", "settlement"], "silver-context"),
                               (["work-items", "--system", "jira", "--since", "2027-01-01"], "silver-work-items"),
                               (["graph", "--name", "INC0010001", "--hops", "2"], "silver-graph")):
            code, out, err = self.cli(*arguments)
            self.assertEqual((code, err), (0, ""), arguments)
            result = json.loads(out)
            self.assertEqual(result["command"], key)
            self.assertIn("never an authority", result["notice"])
            self.assertIn("untrusted", result["untrusted_text_notice"])

    def test_a_result_over_the_budget_is_refused_not_truncated(self):
        code, out, err = self.cli("context", "--text", "Invoice", "--max-output-chars", "200")
        self.assertEqual((code, out), (1, ""))
        self.assertRegex(err, r"requires \d+ characters; --max-output-chars is 200.*been truncated")
        code, out, _ = self.cli("context", "--text", "Invoice", "--max-output-chars", "100000")
        self.assertEqual(code, 0)
        self.assertLessEqual(len(out), 100000)
        self.assertEqual(self.cli("context", "--text", "Invoice", "--max-output-chars", "0")[0], 1)

    def test_paging_options_and_bad_filters_fail_with_a_diagnostic(self):
        first = json.loads(self.cli("work-items", "--limit", "2")[1])
        code, out, _ = self.cli("work-items", "--limit", "2", "--after", first["next_after"],
                                "--expected-state", first["state_token"])
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out)["rows"]), 2)
        code, _, err = self.cli("graph", "--id", "x", "--hops", "9")
        self.assertEqual(code, 1)
        self.assertIn("--hops", err)


class Revocation(base.SilverCase, QueryCase):
    """What the new reads do when sources change before a rebuild (Kata zdda semantics; roborev 1640)."""
    accepted_learning = base.FreshnessTests.accepted_learning
    dispose = base.FreshnessTests.dispose
    second_learning = base.FreshnessTests.second_learning

    def reading_names(self, text="Finance supervisor"):
        with self.serving() as (target, currency):
            context = queries.context(target, currency, text=text)
            process = queries.context(target, currency, text="Invoice reissue")["rows"][0]
        return context, {r["other"]["name"] for r in process["relations"]}

    def test_a_row_resting_only_on_a_rejected_learning_vanishes_from_every_surface_before_a_rebuild(self):
        self.accepted_learning()
        self.dispose(0, "rejected", "req-r1")
        context, neighbours = self.reading_names()
        self.assertEqual((context["matching"], context["withheld"]), (0, 1))
        self.assertNotIn("Finance supervisor", neighbours)
        with self.serving() as (target, currency):
            process = self.node("business_processes", "Invoice reissue")["id"]
            reached = {r["node"]["name"] for r in queries.graph(target, currency, node_id=process, hops=2)["rows"]}
            self.assertNotIn("Finance supervisor", reached)
            self.assertFalse(queries.context(target, currency, node_id=self.node("domain_entities", "Finance supervisor")["id"])["rows"])
            with self.assertRaisesRegex(IndexError_, "withheld"):
                queries.graph(target, currency, node_id=self.node("domain_entities", "Finance supervisor")["id"])

    def test_two_learnings_asserting_one_statement_keep_it_until_both_are_revoked(self):
        self.second_learning()
        self.dispose(0, "rejected", "req-r2")
        context, neighbours = self.reading_names()
        self.assertEqual((context["matching"], context["withheld"]), (1, 0))
        node = context["rows"][0]["node"]
        self.assertEqual(node["behind"], ["learnings-changed"])  # served, and flagged as behind its sources
        self.assertEqual(len(node["asserted_by"]), 2)  # the build's own attribution is kept for the reader to weigh
        self.assertIn("Finance supervisor", neighbours)
        self.dispose(1, "rejected", "req-r3")
        context, neighbours = self.reading_names()
        self.assertEqual((context["matching"], context["withheld"]), (0, 1))
        self.assertNotIn("Finance supervisor", neighbours)

    def test_new_documents_are_pending_not_a_refusal_and_a_deselected_ticket_is_withheld_everywhere(self):
        self.project([*base.work_events(), base.process_event()])
        self.stage([fx.jira_event(60, 120, "EX-900", "Open", "2027-04-01T09:00:00Z")])
        self.qualify()
        with self.serving() as (target, currency):
            result = queries.work_items(target, currency)
            self.assertEqual(sorted(r["ref"] for r in result["rows"]), ["EX-101", "INC0010001"])
            self.assertEqual((result["projection"]["projection_current"], result["projection"]["pending"]["documents"]),
                             (False, 1))
        drop = self.node("work_items", "INC0010001")["path"]
        path = self.root / MANIFEST
        value = json.loads(path.read_text())
        value["renditions"] = [r for r in value["renditions"] if r["path"] != drop]
        path.write_text(json.dumps(value))
        with self.serving() as (target, currency):
            result = queries.work_items(target, currency)
            self.assertEqual(([r["ref"] for r in result["rows"]], result["withheld"]), (["EX-101"], 1))
            self.assertEqual(queries.work_items(target, currency, component="invoice-service")["rows"], [])
            ci = self.node("cmdb_items", "invoice-service")["id"]
            reached = {r["node"]["name"] for r in queries.graph(target, currency, node_id=ci, direction="in")["rows"]}
            self.assertNotIn("INC0010001", reached)

    def test_a_missing_or_foreign_projection_and_a_changed_policy_boundary_are_refused(self):
        self.project()
        self.silver.rename(self.silver.with_name("moved.sqlite3"))
        code, out, err = self.cli("context", "--text", "x")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("projection missing", err)
        self.silver.with_name("moved.sqlite3").rename(self.silver)
        self.assertEqual(self.cli("work-items")[0], 0)
        (self.root / "config/policy.local.json").write_text(
            json.dumps({"audience": "authorized-local", "backup_retention_days": 3}))
        code, _, err = self.cli("work-items")
        self.assertEqual(code, 1)
        self.assertIn("index.policy_hash", err)

    def test_an_unselected_receipt_is_invisible_to_every_surface(self):
        self.stage(base.work_events())
        self.ingest()  # registered and extracted, never reviewed or selected
        self.stage([fx.jira_event(1, 1, "EX-101", "Open", "2027-01-05T09:00:00Z")])
        self.qualify()
        self.stage(base.work_events()[1:])
        self.ingest()
        self.build_silver()
        with self.serving() as (target, currency):
            self.assertEqual([r["ref"] for r in queries.work_items(target, currency)["rows"]], ["EX-101"])
            self.assertEqual(queries.context(target, currency, text="invoice")["rows"], [])
            with self.assertRaises(IndexError_):
                queries.graph(target, currency, name="invoice-service")


if __name__ == "__main__":
    unittest.main()
