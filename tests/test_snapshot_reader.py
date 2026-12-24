"""One published-snapshot session shared by every reader (Kata 52v7). All data is synthetic."""
import json
import time
import unittest
from unittest import mock

from tests import test_published_snapshot as published
from tests.support import WorkspaceCase
from tests import test_silver_projection as base
from tests.test_silver_queries import QueryCase, events as silver_events
from tools.context_index import cli, context_index as index, proof_cache, renditions, silver_queries as queries, snapshot
from tools.context_index.context_index import IndexError_
from tools.review_events import corrections, event_store as events


class Rendition(WorkspaceCase):
    """The synthetic workspace of ``RenditionSnapshot`` with its helpers, without re-running its tests."""
    _helpers = published.RenditionSnapshot
    registration, selected_text, cli = _helpers.registration, _helpers.selected_text, _helpers.cli
    newer_version, select_edition, chain_version = (
        _helpers.newer_version, _helpers.select_edition, _helpers.chain_version)
    del _helpers


    def setUp(self):
        super().setUp()
        clock = mock.patch.object(proof_cache, "_now_ns", lambda: time.time_ns() + 3 * 10 ** 9)
        clock.start()
        self.addCleanup(clock.stop)
        events.initialize(self.root)
        self.path = self.selected_text()["rendition"]


class Selected(Rendition):
    """Reads that must agree on one snapshot: the selection-scoped CLI reads and the document reads."""

    def stamps(self, *operations):
        found = {}
        for operation in operations:
            code, out, err = self.cli(*operation)
            self.assertEqual((code, err), (0, ""), operation)
            found[operation] = {key: value for key, value in json.loads(out).items()
                                if key in ("index_published_at", "pending_documents", "pending_paths", "stale_paths")}
        return found

    def test_every_reader_stamps_the_same_snapshot_fields(self):
        from tools.intake import store
        store.initialize(self.root)
        self.newer_version()
        self.select_edition()
        found = self.stamps(("status",), ("search", "first"), ("get", self.path), ("catalog", "--selected", "--summary"),
                            ("review-events",), ("omission", "--receipt", "D1"), ("match-cards", "Who owns notes?"))
        [first, *rest] = found.values()
        self.assertEqual(first["pending_documents"], 1)
        self.assertEqual(first["stale_paths"], [{"path": self.path, "reason": "superseded"}])
        for operation, stamp in found.items():
            self.assertEqual(stamp, first, operation)

    def test_a_publication_swapped_in_during_a_selection_scoped_read_is_refused(self):
        real = cli.Selection.recheck

        def swapped(selection):
            time.sleep(1.1)  # published_at has one-second resolution
            with mock.patch.dict("os.environ", {index.FULL_BUILD: "1"}):  # a whole new generation swapped in
                self.build()
            return real(selection)
        with mock.patch.object(cli.Selection, "recheck", swapped):
            code, out, err = self.cli("review-events")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("became stale during read", err)

    def test_a_publication_swapped_in_during_a_document_read_is_never_a_mixed_snapshot(self):
        real = cli._dispatch_query

        def swapped(connection, root, db, state, args, preflight):
            result = real(connection, root, db, state, args, preflight)
            (self.root / "documents/AGENTS.md").write_text("# Agents\n\nEdited and republished mid-read.\n")
            self.build()
            return result
        with mock.patch.object(cli, "_dispatch_query", swapped):
            code, out, err = self.cli("get", "documents/AGENTS.md")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("became stale during read", err)

    def test_a_pure_republication_during_a_document_read_serves_the_one_held_snapshot(self):
        """Pre-existing: a reader holding the index file answers wholly from it (never mixed) even when an
        identical publication replaces the file mid-read; only selection-scoped reads, which reopen the
        index to recheck, refuse that (see ``docs/design/published-snapshot-reader.md``)."""
        real = cli._dispatch_query
        before = json.loads(self.cli("get", "documents/AGENTS.md")[1])

        def swapped(*arguments):
            result = real(*arguments)
            time.sleep(1.1)
            self.build()
            return result
        with mock.patch.object(cli, "_dispatch_query", swapped):
            code, out, err = self.cli("get", "documents/AGENTS.md")
        self.assertEqual((code, err), (0, ""))
        served = json.loads(out)
        self.assertEqual((served["pieces"], served["index_published_at"]),
                         (before["pieces"], before["index_published_at"]))

    def test_a_whole_index_change_during_a_read_names_its_reason(self):
        real = cli._dispatch_query

        def changed(*arguments):
            result = real(*arguments)
            (self.root / "config/policy.local.json").write_text(json.dumps({"excluded_name_patterns": ["zzz"]}))
            return result
        with mock.patch.object(cli, "_dispatch_query", changed):
            code, _, err = self.cli("search", "first")
        self.assertEqual(code, 1)
        self.assertIn("became stale during read; run build. metadata changed", err)


class VersionBoundary(Rendition):
    """``selected_successors`` and ``_superseded`` share one boundary: they agree on every hop variant."""

    def verdicts(self, *hops):
        """``(selected_successors says the published D1 is replaced, _superseded lists D1)`` for a chain to D4."""
        original = next(r["id"] for r in published.catalog.read_records(self.root, receipt="D1")["records"]
                        if r["data"].get("role") == "original")
        parent = original
        for number, (options, overrides) in enumerate(hops, start=2):
            self.chain_version(f"A-hop{number}", f"D{number}", parent, **options, **overrides)
            parent = f"A-hop{number}"
        published_selection = json.loads(json.dumps(self.config))
        self.select_edition(f"D{len(hops) + 1}")
        live = json.loads(self.manifest.read_text())
        engine = index.rendition_api(self.root)
        replaced = renditions.selected_successors(self.root, published_selection, live, engine, {self.path})
        head = {**live, "renditions": live["renditions"][-1:]}
        listed = {row["receipt_id"] for row in renditions.superseded(self.root, head, engine)}
        return bool(replaced), "D1" in listed

    def test_both_walks_reach_a_valid_chain(self):
        self.assertEqual(self.verdicts(({}, {}), ({}, {}), ({}, {})), (True, True))

    def test_both_walks_stop_at_the_same_refused_hop(self):
        for label, hop in (("audience", {"audience": "human"}), ("excluded", {"coverage": "excluded"}),
                           ("path", {"path": "forbidden/hop.txt"})):
            with self.subTest(label):
                self.setUp()
                self.assertEqual(self.verdicts(({}, {}), ({}, hop), ({}, {})), (False, False))

    def test_both_walks_refuse_a_noncanonical_terminal_edition(self):
        self.assertEqual(self.verdicts(({}, {}), ({"canonical": False}, {})), (False, False))

    def test_a_terminal_in_another_audience_hides_nothing_in_either_walk(self):
        self.assertEqual(self.verdicts(({}, {}), ({}, {"audience": "human"})), (False, False))


class Paging(QueryCase, base.SilverCase):
    """A Silver cursor survives an overlay edit that touches none of its rows and refuses one that does."""

    def setUp(self):
        super().setUp()
        self.project(silver_events())
        corrections.initialize(self.root)

    def correct(self, table, name, request):
        row = self.node(table, name)
        corrections.append(self.root, [{
            "kind": "dispute", "locator": row["locator"], "claim": name, "summary": "Mistyped.",
            "source": {"type": "question", "question": "Which?", "answer": "Other.", "answered_by": "owner",
                       "answered_on": "2024-05-01"}}], "tester", request, corrections.status(self.root)["state_token"])

    def test_an_unrelated_overlay_edit_keeps_the_cursor_valid(self):
        first = self.read(queries.work_items, limit=1, system="jira")
        self.correct("business_processes", "Payment settlement", "req-p1")
        again = self.read(queries.work_items, limit=1, system="jira")
        self.assertEqual(again["state_token"], first["state_token"])
        second = self.read(queries.work_items, limit=1, system="jira", after=first["next_after"],
                           expected_state=first["state_token"])
        self.assertNotEqual(second["rows"], first["rows"])

    def test_an_edit_to_a_row_being_paged_refuses_the_next_page(self):
        first = self.read(queries.work_items, limit=1)
        self.correct("work_items", first["rows"][0]["ref"], "req-p2")
        with self.assertRaisesRegex(IndexError_, "changed since that page"):
            self.read(queries.work_items, limit=1, after=first["next_after"], expected_state=first["state_token"])

    def test_the_cli_and_the_module_give_the_same_rows_and_token(self):
        code, out, _ = self.cli("work-items", "--limit", "2")
        module = self.read(queries.work_items, limit=2)
        shown = json.loads(out)
        self.assertEqual((code, shown["rows"], shown["state_token"], shown["next_after"]),
                         (0, module["rows"], module["state_token"], module["next_after"]))


class Resolve(unittest.TestCase):
    def test_resolve_matches_the_two_step_path_every_reader_used(self):
        from tests.support import WorkspaceCase

        class Case(WorkspaceCase):
            def runTest(self):
                pass
        case = Case()
        case.setUp()
        self.addCleanup(case.doCleanups)
        manifest, config, checksum, db = snapshot.resolve(case.root, case.manifest, case.db)
        self.assertEqual((manifest, db), (case.manifest, case.db))
        self.assertEqual((config, checksum), index.load_manifest(case.manifest, case.root))


if __name__ == "__main__":
    unittest.main()
