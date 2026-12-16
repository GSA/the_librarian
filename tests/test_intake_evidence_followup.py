"""Collector evidence batch follow-up (Kata 29rb): omissions, supersession, acknowledgment, origin kind,
lineage and load preflight. All data is synthetic."""
import contextlib
import io
import json
import unittest.mock

from tests import evidence_fixtures as fx
from tests.test_intake_evidence import MANIFEST, EvidenceCase, all_kinds
from tools.catalog import catalog_store as catalog
from tools.intake import cohort, evidence, model_review, omissions, store
from tools.intake.contracts import IntakeError

DONE = "Resolved: retries no longer duplicate the invoice line."


def jira(seq, number, status, *, of=None, text=None, issue="EX-101"):
    return fx.jira_event(seq, number, issue, status, "2027-01-%02dT09:00:00Z" % (5 + number), correction_of=of,
                         **({"description": text} if text else {}))


def unretained(event):
    for file in event["files"]:
        file["retained"], file["path"] = False, None
    event["_blobs"] = []
    return event


class OmissionRowTests(EvidenceCase):
    def record(self, entries):
        with store.locked(self.root) as c, c:
            omissions.record_qualification(c, "sys", entries)
            return {r["path"]: (r["disposition"], r["receipt_id"]) for r in c.execute("SELECT * FROM omissions")}

    def test_a_later_entry_for_a_path_sees_the_rows_earlier_entries_wrote(self):
        pending = {"relative": "p/a.json", "qualification": "pending-review", "review_code": "x", "receipt_id": "D1"}
        qualified = {"relative": "p/a.json", "qualification": "qualified", "receipt_id": "D2"}
        # The pending row an earlier entry wrote is dropped by the qualified revision that follows it.
        self.assertEqual(self.record([pending, qualified]), {})

    def test_a_revision_that_does_not_qualify_never_writes_over_a_served_path(self):
        pending = {"relative": "p/a.json", "qualification": "pending-review", "review_code": "x", "receipt_id": "D2"}
        qualified = {"relative": "p/a.json", "qualification": "qualified", "receipt_id": "D1"}
        self.assertEqual(self.record([qualified, pending]), {})

    def test_an_unqualified_revision_over_a_selected_ancestor_gives_no_false_not_indexed_answer(self):
        self.stage([jira(1, 1, "Open")])
        self.qualify()
        kept = self.selected()
        self.stage([jira(2, 5, "Done", of=1, text="Unreviewable revision text.")])
        transport, _ = self._transport(incomplete_text="Unreviewable")
        report = evidence.qualify(
            self.root, self.batch, profile=fx.PROFILE, audience=fx.AUDIENCE, actor="evidence-runner",
            policy_path="config/standing-policy.local.json", manifest=MANIFEST, model="gpt-5.6-terra",
            transport=transport, context=["documents/context.md"])
        self.assertEqual(report["counts"]["qualification"], {"pending-review": 1})
        path = "EX-101/EX-101.ticket.json"
        answer = omissions.lookup(self.root, renditions=kept, path=path)
        self.assertNotEqual(answer["status"], "not-indexed")
        self.assertEqual(omissions.lookup(self.root, renditions=kept, receipt=kept[0]["receipt_id"])["status"],
                         "indexed")


class SupersessionTests(EvidenceCase):
    def test_an_intermediate_revision_retired_in_the_batch_is_superseded_not_qualified(self):
        self.stage([jira(1, 1, "Open"), jira(2, 5, "Done", of=1, text=DONE)])
        first, _ = self.qualify()
        self.assertEqual(first["counts"]["qualification"], {"qualified": 1, "superseded": 1})
        self.assertEqual((first["counts"]["retired_revisions"], len(self.selected())), (1, 1))
        selected = self.selected()
        self.assertEqual([e["receipt_id"] for e in first["entries"] if e["qualification"] == "qualified"],
                         [selected[0]["receipt_id"]])
        requests = self.ledger_requests()
        replay, _ = self.qualify()
        self.assertEqual(replay["counts"]["qualification"], {"qualified": 1, "superseded": 1})
        self.assertEqual((self.selected(), self.ledger_requests()), (selected, requests))
        self.assertEqual({h["path"] for h in self.search("Resolved")}, {selected[0]["path"]})

    def test_overlapping_windows_keep_only_the_newest_revision_selected(self):
        self.stage([jira(1, 1, "Open"), jira(2, 5, "Done", of=1, text=DONE)])
        self.qualify()
        self.stage([jira(2, 5, "Done", of=1, text=DONE),
                    jira(3, 6, "Closed", of=5, text="Closed: the duplicate invoice line is fixed.")])
        overlap, _ = self.qualify()
        self.assertEqual(overlap["counts"]["qualification"], {"qualified": 1, "superseded": 1})
        selected = self.selected()
        self.assertEqual(len(selected), 1)
        newest = next(e for e in overlap["entries"] if e["qualification"] == "qualified")
        self.assertEqual(selected[0]["receipt_id"], newest["receipt_id"])
        self.assertEqual({h["path"] for h in self.search("Closed")}, {selected[0]["path"]})
        self.assertEqual(self.search("Resolved"), [])


class AcknowledgeTests(EvidenceCase):
    def failing(self, code, text):
        good, _ = self._transport()

        def transport(model, messages):
            if text in messages[-1]["content"]:
                raise model_review.TransportError(code)
            return good(model, messages)
        return transport

    def run_qualify(self, transport, **extra):
        return evidence.qualify(
            self.root, self.batch, profile=fx.PROFILE, audience=fx.AUDIENCE, actor="evidence-runner",
            policy_path="config/standing-policy.local.json", manifest=MANIFEST, model="gpt-5.6-terra",
            transport=transport, context=["documents/context.md"], **extra)

    def test_a_settled_run_names_its_cursor(self):
        self.stage([jira(1, 1, "Open")])
        counts = self.qualify()[0]["counts"]
        self.assertEqual((counts["acknowledge"]["seq"], counts["unsettled"]), (1, []))

    def test_a_transport_error_withholds_the_cursor_and_exits_one(self):
        self.stage([jira(1, 1, "Open"), jira(2, 2, "Open", issue="EX-102")])
        report = self.run_qualify(self.failing("http-500", "EX-102"))
        counts = report["counts"]
        self.assertEqual(counts["transport_errors"], {"http-500": 1})
        self.assertEqual((counts["acknowledge"], counts["unsettled"]), (None, ["transport-errors"]))

    def test_a_replacement_held_for_capacity_withholds_the_cursor(self):
        from tools.context_index import renditions
        self.stage([jira(1, 1, "Open")])
        self.qualify()
        self.stage([jira(2, 5, "Done", of=1, text=DONE)])
        with unittest.mock.patch.object(renditions, "MAX_SELECTIONS", 1):
            counts = self.qualify()[0]["counts"]
        self.assertEqual((counts["acknowledge"], counts["unsettled"]), (None, ["selection-capacity"]))

    def test_a_narrowed_review_withholds_the_cursor(self):
        self.stage([jira(1, 1, "Open"), jira(2, 2, "Open", issue="EX-102")])
        first = self.ingest()["entries"][0]["receipt_id"]
        counts = self.qualify(receipts=[first])[0]["counts"]
        self.assertEqual((counts["acknowledge"], counts["unsettled"]), (None, ["not-in-receipts"]))
        self.stage([jira(1, 1, "Open")])
        narrowed = self.qualify(max_parts=1)[0]["counts"]
        self.assertIsNotNone(narrowed["acknowledge"])

    def test_main_exits_one_unless_settled(self):
        self.stage([jira(1, 1, "Open"), jira(2, 2, "Open", issue="EX-102")])
        argv = ["qualify", "--root", str(self.root), "--batch", str(self.batch), "--profile", fx.PROFILE,
                "--audience", fx.AUDIENCE, "--actor", "evidence-runner", "--policy",
                "config/standing-policy.local.json", "--manifest", MANIFEST, "--model", "gpt-5.6-terra",
                "--models-config", str(self.root / "models.json"), "--context", "documents/context.md"]

        def run(transport):
            out = io.StringIO()
            with unittest.mock.patch.object(cohort, "_transport", return_value=transport), \
                    contextlib.redirect_stdout(out):
                return evidence.main(argv), json.loads(out.getvalue())["counts"]
        code, counts = run(self.failing("http-500", "EX-102"))
        self.assertEqual((code, counts["acknowledge"]), (1, None))
        code, counts = run(self._transport()[0])
        self.assertEqual((code, counts["acknowledge"]["seq"]), (0, 2))


class OriginTests(EvidenceCase):
    def test_a_batch_naming_a_local_path_or_operator_origin_is_refused_before_any_write(self):
        for kind in ("local-path", "operator-supplied"):
            events = [jira(1, 1, "Open")]
            events[0]["origin"]["kind"] = kind
            self.stage(events)
            self.assertRefused("batch_origin_unsupported")

    def test_a_declared_remote_locator_is_recorded_unchanged(self):
        events = [jira(1, 1, "Open")]
        events[0]["origin"]["locator"] = "https://tracker.example.invalid/browse/EX-101#comment-7 (a b)"
        self.stage(events)
        entry = self.ingest()["entries"][0]
        origin = self.sidecar(entry)["origin"]
        self.assertEqual((origin["kind"], origin["locator"]),
                         ("declared-remote", "https://tracker.example.invalid/browse/EX-101#comment-7 (a b)"))


class LineageTests(EvidenceCase):
    def test_a_revision_through_an_unretained_intermediate_still_supersedes_the_first(self):
        self.stage([jira(1, 1, "Open")])
        self.qualify()
        v1 = self.selected()[0]
        self.stage([unretained(jira(2, 5, "Done", of=1)), jira(3, 6, "Closed", of=5, text=DONE)])
        report, _ = self.qualify()
        entry = report["entries"][0]
        self.assertEqual(entry["supersedes"], [v1["receipt_id"]])
        selected = self.selected()
        self.assertEqual((len(selected), selected[0]["receipt_id"] != v1["receipt_id"]), (1, True))
        self.assertEqual(report["counts"]["retired_revisions"], 1)


class PreflightTests(EvidenceCase):
    def rewrite(self, change):
        path = self.batch / evidence.MANIFEST
        manifest = json.loads(path.read_text())
        change(manifest)
        manifest["batch_id"] = evidence.batch_id(manifest)
        path.write_bytes(fx.canonical(manifest))

    def refused(self, code, change, events=None):
        self.stage(events or [jira(1, 1, "Open"), jira(2, 2, "Open", issue="EX-102")])
        self.rewrite(change)
        before = self.ledger_requests()
        with self.assertRaises(IntakeError) as caught:
            self.ingest()
        self.assertIn(caught.exception.code, (code,) if isinstance(code, str) else code)
        self.assertEqual(self.ledger_requests(), before)
        self.assertEqual(catalog.read_records(self.root, limit=10)["records"], [])

    def test_event_and_producer_field_types_are_checked(self):
        for change in (lambda m: m["events"][1].update(changed_fields="all"),
                       lambda m: m["events"][1].update(changed_sections=[1]),
                       lambda m: m["events"][1]["origin"].update(instance=7),
                       lambda m: m["events"][1].update(upstream_version=""),
                       lambda m: m["producer"].update(product=None)):
            self.refused("invalid_batch", change)

    def test_empty_attachment_id_is_refused(self):
        events = [jira(1, 1, "Open"), fx.servicenow_event(
            2, 2, "kb_knowledge", "kb0001", {"number": "KB1", "short_description": "Reissue"}, "2027-01-07T09:00:00Z",
            markdown="# Reissue\n\nSteps.\n", attachments=[("d.png", b"\x89PNG")])]
        self.refused("invalid_batch", lambda m: m["events"][1]["files"][-1].update(attachment_id=""), events)

    def test_text_limits_and_control_characters_are_checked_by_the_upload_rules(self):
        for change in (lambda m: m["events"][1]["origin"].update(locator="https://x.example.invalid/" + "a" * 2100),
                       lambda m: m["events"][1]["origin"].update(system="jira\x07"),
                       lambda m: m["events"][1]["origin"].update(upstream_id="EX-\u00e9"),
                       lambda m: m["events"][1].update(upstream_version="v" * 300)):
            self.refused(("invalid_origin", "invalid_request"), change)

    def test_a_long_or_unusual_filename_becomes_a_valid_upload_name(self):
        # A long or unusual filename is made a valid upload name, so it is accepted, never half-written.
        self.stage([jira(1, 1, "Open")])
        self.rewrite(lambda m: m["events"][0]["files"][2].update(filename="caf\u00e9 " + "x" * 250 + ".json"))
        self.assertEqual(self.ingest()["counts"]["outcome"]["extracted"], 1)

    def test_non_text_bytes_are_refused_before_any_write(self):
        bad = fx.event(2, 2, "servicenow", "servicenow", "incident/x", "2027-01-07T09:00:00Z", "v1",
                       [fx.Blob("rendition:structured-record", "x.record.json", "application/json", b"\xff\xfe\x00")],
                       locator="https://itsm.example.invalid/x", correction_of=None, complete=True, instance=None)
        self.refused("type_mismatch", lambda m: None, [jira(1, 1, "Open"), bad])

    def test_unused_text_mimes_constant_is_gone(self):
        self.assertFalse(hasattr(evidence, "TEXT_MIMES"))

    def test_a_valid_batch_still_loads(self):
        self.stage(all_kinds())
        self.assertEqual(self.ingest()["counts"]["outcome"]["extracted"], 6)


class EvalTests(unittest.TestCase):
    def test_the_synthetic_eval_reports_aggregate_counts_for_this_tree(self):
        import subprocess
        import sys
        from tests.support import ROOT
        done = subprocess.run([sys.executable, "tools/diagnostics/evidence_batch_eval.py", "--tree", str(ROOT),
                               "--metrics", "origin,malformed,older_after_newer"], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        results = json.loads(done.stdout)["results"]
        self.assertEqual(results["origin"], {"batches_refused": 1, "labelled_declared_remote": 0, "local_path_events": 1})
        self.assertEqual((results["malformed"]["refused_whole"], results["malformed"]["partial_writes"]), (6, 0))
        self.assertEqual(results["older_after_newer"], {"cases": 2, "records_with_several_selected": 0})


class ReplayAfterNewerTests(EvidenceCase):
    def test_replaying_only_the_older_window_after_a_newer_revision_qualified_stays_superseded(self):
        self.stage([jira(1, 1, "Open")])
        self.qualify()
        self.stage([jira(2, 5, "Done", of=1, text=DONE)])
        self.qualify()
        selected = self.selected()
        self.stage([jira(1, 1, "Open")])
        replay, _ = self.qualify()
        self.assertEqual(replay["counts"]["qualification"], {"superseded": 1})
        self.assertEqual(self.selected(), selected)
        answer = omissions.lookup(self.root, renditions=selected, path="EX-101/EX-101.ticket.json")
        self.assertNotEqual(answer["status"], "not-indexed")
        with store.locked(self.root) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM omissions").fetchone()[0], 0)


class PublicationTests(EvidenceCase):
    def test_a_refused_publication_withholds_the_cursor(self):
        self.stage([jira(1, 1, "Open")])
        self.qualify()
        policy_file = self.root / "config/standing-policy.local.json"
        raw = json.loads(policy_file.read_text())
        raw["version"] += 1
        policy_file.write_text(json.dumps(raw))
        self.stage([jira(2, 2, "Open", issue="EX-102")])
        counts = self.qualify()[0]["counts"]
        self.assertEqual(counts["published"], 0)
        self.assertEqual((counts["acknowledge"], counts["unsettled"]), (None, ["publication-failed"]))


class OlderRevisionAfterNewerTests(EvidenceCase):
    """Qualifying or replaying v1 after its correction v2 is selected must never select both."""

    def assert_only_newest(self, report, newest):
        self.assertEqual([r["receipt_id"] for r in self.selected()], [newest])
        self.assertEqual(report["counts"]["qualification"], {"superseded": 1})
        self.assertEqual(len(self.search("Resolved")), 1)
        self.assertEqual(self.search("Open"), [])

    def test_a_v1_that_never_qualified_stays_superseded_when_replayed_after_v2_is_selected(self):
        self.stage([jira(1, 1, "Open")])
        self.run_qualify_failing()
        self.assertEqual(self.selected(), [])
        self.stage([jira(2, 5, "Done", of=1, text=DONE)])
        self.qualify()
        (newest,) = [r["receipt_id"] for r in self.selected()]
        self.stage([jira(1, 1, "Open")])
        replay, _ = self.qualify()
        self.assert_only_newest(replay, newest)

    def test_ingesting_v1_then_v2_then_qualifying_v1_selects_only_v2(self):
        self.stage([jira(1, 1, "Open")])
        self.ingest()
        self.stage([jira(2, 5, "Done", of=1, text=DONE)])
        self.qualify()
        (newest,) = [r["receipt_id"] for r in self.selected()]
        self.stage([jira(1, 1, "Open")])
        report, _ = self.qualify()
        self.assert_only_newest(report, newest)

    def run_qualify_failing(self):
        def transport(model, messages):
            raise model_review.TransportError("http-500")
        return evidence.qualify(
            self.root, self.batch, profile=fx.PROFILE, audience=fx.AUDIENCE, actor="evidence-runner",
            policy_path="config/standing-policy.local.json", manifest=MANIFEST, model="gpt-5.6-terra",
            transport=transport, context=["documents/context.md"])
