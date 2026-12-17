"""Collector evidence batches (``collector.batch/v1``) through durable intake (Kata 97fv). All data is synthetic."""
import contextlib
import hashlib
import json
from pathlib import Path
import unittest
import unittest.mock

from tests import evidence_fixtures as fx
from tests.test_intake_cohort import QualifyCase
from tools.catalog import catalog_store as catalog
from tools.context_index import context_index as index, packets
from tools.intake import evidence, store, upload
from tools.intake.contracts import IntakeError

INDEX = "tools/context_index/.local/index.sqlite3"
MANIFEST = "config/selection.local.json"


class EvidenceCase(QualifyCase):
    def setUp(self):
        super().setUp()
        self.batch = Path(self.temp.name) / "batch"

    def stage(self, events, **options):
        return fx.write(self.batch, events, **options)

    def ingest(self, **extra):
        return evidence.ingest(self.root, self.batch, profile=fx.PROFILE, audience=fx.AUDIENCE,
                               actor="evidence-runner", **extra)

    def qualify(self, **extra):
        transport, calls = self._transport()
        report = evidence.qualify(
            self.root, self.batch, profile=fx.PROFILE, audience=fx.AUDIENCE, actor="evidence-runner",
            policy_path="config/standing-policy.local.json", manifest=MANIFEST, model="gpt-5.6-terra",
            transport=transport, context=["documents/context.md"], **extra)
        return report, calls

    def selected(self):
        path = self.root / MANIFEST
        return json.loads(path.read_text())["renditions"] if path.is_file() else []

    def search(self, query, **options):
        with contextlib.closing(index.readonly(self.root / INDEX)) as db:
            return index.search(db, query, 20, None, root=self.root, **options)["hits"]

    def sidecar(self, entry):
        return json.loads((self.root / entry["original"]).with_name(upload.SIDECAR).read_bytes())

    def ledger_requests(self):
        return store.correlation_ids(self.root)

    def assertRefused(self, code, **extra):
        before = self.ledger_requests()
        with self.assertRaises(IntakeError) as caught:
            self.ingest(**extra)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.ledger_requests(), before)
        self.assertEqual(catalog.read_records(self.root, limit=10)["records"], [])


def all_kinds():
    return [
        fx.jira_event(1, 1, "EX-101", "Open", "2027-01-05T09:00:00Z"),
        fx.servicenow_event(2, 2, "incident", "inc0001",
                            {"number": "INC0010001", "short_description": "Invoice export fails nightly",
                             "state": "2"}, "2027-01-06T09:00:00Z"),
        fx.servicenow_event(3, 3, "kb_knowledge", "kb0001",
                            {"number": "KB0000001", "short_description": "Reissue an invoice",
                             "workflow_state": "published"}, "2027-01-07T09:00:00Z",
                            markdown="# Reissue an invoice\n\nPublished steps to reissue an invoice.\n",
                            attachments=[("diagram.png", b"\x89PNG synthetic")]),
        *fx.cmdb_events(),
    ]


class IngestTests(EvidenceCase):
    def test_every_structured_class_is_registered_extracted_and_bound_to_its_retained_bytes(self):
        manifest = self.stage(all_kinds())
        report = self.ingest()
        counts = report["counts"]
        self.assertEqual(counts["outcome"]["extracted"], 6)
        self.assertEqual((counts["events"], counts["revisions"], counts["partial_events"]), (5, 0, 0))
        self.assertEqual(counts["acknowledge"], {"profile": fx.PROFILE, "consumer": "example-librarian", "seq": 11})
        # A ticket ingests its normalized form (not the repeated Markdown or raw artifact); a knowledge article
        # its structured record and published Markdown; an attachment is bound by hash, not read.
        self.assertEqual(counts["files_skipped"], {"attachment": 1, "duplicate-rendition": 1, "not-selected": 5})
        by_role = {}
        for entry in report["entries"]:
            by_role.setdefault(entry["role"], []).append(entry)
        self.assertEqual({k: len(v) for k, v in by_role.items()},
                         {"rendition:normalized-ticket": 1, "rendition:structured-record": 4,
                          "rendition:markdown": 1})
        ticket = by_role["rendition:normalized-ticket"][0]
        event = manifest["events"][0]
        wanted = next(f for f in event["files"] if f["role"] == "rendition:normalized-ticket")
        self.assertEqual(hashlib.sha256((self.root / ticket["original"]).read_bytes()).hexdigest(), wanted["sha256"])
        sidecar = self.sidecar(ticket)
        self.assertEqual(sidecar["version"], 3)
        self.assertEqual((sidecar["origin"]["kind"], sidecar["origin"]["system"], sidecar["origin"]["version"]),
                         ("declared-remote", "jira", event["upstream_version"]))
        declared = sidecar["origin"]["collector"]
        self.assertEqual((declared["receipt_id"], declared["observed_at"], declared["upstream_effective_at"],
                          declared["scan_completeness"], declared["correction_of"], declared["seq"]),
                         (event["receipt_id"], event["observed_at"], "2027-01-05T09:00:00Z", "complete", None, 1))
        self.assertEqual({(b["role"], b["sha256"]) for b in declared["bindings"]},
                         {(f["role"], f["sha256"]) for f in event["files"]})
        knowledge = by_role["rendition:markdown"][0]
        self.assertEqual({b["role"] for b in self.sidecar(knowledge)["origin"]["collector"]["bindings"]},
                         {"artifact", "rendition:structured-record", "rendition:markdown", "attachment"})
        # ServiceNow and CMDB: the CMDB class survives in the retained record, and the upstream clock is
        # kept apart from the observed time.
        cmdb = next(e for e in by_role["rendition:structured-record"] if e["name"].startswith("cmdb_ci-"))
        self.assertEqual(json.loads((self.root / cmdb["original"]).read_bytes())["fields"]["sys_class_name"],
                         "cmdb_ci_appl")
        clock = self.sidecar(cmdb)["origin"]["collector"]
        self.assertEqual((clock["upstream_effective_at"], clock["observed_at"]),
                         ("2027-01-10T08:00:00Z", "2027-01-15T10:00:10Z"))

    def test_replay_and_overlapping_batches_change_nothing(self):
        self.stage(all_kinds())
        first = self.ingest()
        requests = self.ledger_requests()
        revision = catalog.status(self.root)["state_token"]
        again = self.ingest()
        self.assertEqual(again["counts"]["outcome"]["extracted"], 6)
        self.assertEqual([e["receipt_id"] for e in again["entries"]], [e["receipt_id"] for e in first["entries"]])
        self.assertEqual((self.ledger_requests(), catalog.status(self.root)["state_token"]), (requests, revision))
        # A later window that repeats part of the first (an unacknowledged replay) adds only its new event.
        self.stage(all_kinds()[3:] + [fx.jira_event(20, 60, "EX-202", "Open", "2027-01-20T09:00:00Z")])
        overlap = self.ingest()
        self.assertEqual(overlap["counts"]["outcome"]["extracted"], 3)
        self.assertEqual(len(self.ledger_requests()), len(requests) + 3)  # one new record: upload, extract, register

    def test_a_correction_chain_is_a_version_chain_and_the_latest_revision_replaces_older_ones(self):
        self.stage([fx.jira_event(1, 1, "EX-101", "Open", "2027-01-05T09:00:00Z")])
        first = self.qualify()[0]
        self.assertEqual(first["counts"]["qualification"], {"qualified": 1})
        v1 = self.selected()[0]
        self.assertEqual({h["path"] for h in self.search("duplicate invoice")}, {v1["path"]})
        self.stage([fx.jira_event(2, 5, "EX-101", "Done", "2027-01-08T09:00:00Z", correction_of=1,
                                  description="Resolved: retries no longer duplicate the invoice line.")])
        second, _ = self.qualify()
        self.assertEqual(second["counts"]["revisions"], 1)
        self.assertEqual(second["counts"]["retired_revisions"], 1)
        selected = self.selected()
        self.assertEqual(len(selected), 1)
        self.assertNotEqual(selected[0]["receipt_id"], v1["receipt_id"])
        entry = second["entries"][0]
        self.assertEqual(entry["supersedes"], [v1["receipt_id"]])
        self.assertEqual(self.sidecar(entry)["correction_of"], self.sidecar(first["entries"][0])["submission_id"])
        self.assertEqual(self.sidecar(entry)["origin"]["collector"]["correction_of"], fx.receipt_id(1))
        self.assertEqual({h["path"] for h in self.search("duplicate invoice")}, {selected[0]["path"]})
        self.assertEqual({h["path"] for h in self.search("Resolved")}, {selected[0]["path"]})
        with contextlib.closing(index.readonly(self.root / INDEX)) as db:
            manifest, _ = index.load_manifest(self.root / MANIFEST, self.root)
            locator = self.search("Resolved")[0]["locator"]
            old_locator = locator.replace(selected[0]["path"], v1["path"])
            old = packets.packet(db, manifest, old_locator, 60000, root=self.root)
        self.assertEqual((old["status"], old["superseded_by_receipt"]),
                         ("superseded", selected[0]["receipt_id"]))

    def test_a_revision_that_does_not_qualify_leaves_the_earlier_one_selected(self):
        self.stage([fx.jira_event(1, 1, "EX-101", "Open", "2027-01-05T09:00:00Z")])
        self.qualify()
        kept = self.selected()
        self.stage([fx.jira_event(2, 5, "EX-101", "Done", "2027-01-08T09:00:00Z", correction_of=1,
                                  description="Unreviewable revision text.")])
        transport, _ = self._transport(incomplete_text="Unreviewable")
        report = evidence.qualify(
            self.root, self.batch, profile=fx.PROFILE, audience=fx.AUDIENCE, actor="evidence-runner",
            policy_path="config/standing-policy.local.json", manifest=MANIFEST, model="gpt-5.6-terra",
            transport=transport, context=["documents/context.md"])
        self.assertEqual(report["counts"]["qualification"], {"pending-review": 1})
        self.assertEqual(report["counts"]["retired_revisions"], 0)
        self.assertEqual(self.selected(), kept)

    def test_a_replacement_held_by_a_full_manifest_is_counted_and_keeps_the_older_revision(self):
        from tools.context_index import renditions
        self.stage([fx.jira_event(1, 1, "EX-101", "Open", "2027-01-05T09:00:00Z")])
        self.qualify()
        kept = self.selected()
        self.stage([fx.jira_event(2, 5, "EX-101", "Done", "2027-01-08T09:00:00Z", correction_of=1,
                                  description="Resolved: retries no longer duplicate the invoice line.")])
        with unittest.mock.patch.object(renditions, "MAX_SELECTIONS", 1):
            report, _ = self.qualify()
        self.assertEqual((report["counts"]["replacements_held_for_capacity"], report["counts"]["retired_revisions"]),
                         (1, 0))
        self.assertEqual(self.selected(), kept)

    def test_a_blob_changed_after_validation_withholds_acknowledgment(self):
        manifest = self.stage([fx.jira_event(1, 1, "EX-101", "Open", "2027-01-05T09:00:00Z")])
        target = self.batch / next(f for f in manifest["events"][0]["files"]
                                   if f["role"] == "rendition:normalized-ticket")["path"]
        real = evidence.load

        def load_then_change(*args, **kwargs):
            loaded = real(*args, **kwargs)
            target.write_bytes(b"{}\n")
            return loaded
        with unittest.mock.patch.object(evidence, "load", load_then_change):
            report = self.ingest()
        self.assertEqual(report["counts"]["outcome"]["changed-since-intake"], 1)
        self.assertIsNone(report["counts"]["acknowledge"])

    def test_a_partial_scan_publishes_low_confidence_with_its_own_reason(self):
        self.stage([
            fx.servicenow_event(1, 1, "incident", "inc0002",
                                {"number": "INC0010002", "short_description": "Quartz payment queue stalls",
                                 "state": "2"}, "2027-01-06T09:00:00Z", complete=False),
            fx.servicenow_event(2, 2, "incident", "inc0003",
                                {"number": "INC0010003", "short_description": "Quartz payment retries late",
                                 "state": "2"}, "2027-01-06T10:00:00Z")])
        report, _ = self.qualify()
        self.assertEqual(report["counts"]["qualification"], {"qualified": 2})
        self.assertEqual(report["counts"]["partial_events"], 1)
        hits = {h["excerpt"]: h["confidence"] for h in self.search("Quartz")}
        levels = sorted((c["level"], tuple(c["reasons"])) for c in hits.values())
        self.assertIn(("low", ("partial-scan",)), levels)
        self.assertEqual([lv for lv, _ in levels].count("normal"), 1)
        self.assertEqual(len(self.search("Quartz", low_confidence="exclude")), 1)

    def test_a_cmdb_item_and_its_relationship_are_searchable_with_their_class_and_edge(self):
        self.stage(fx.cmdb_events())
        report, _ = self.qualify()
        self.assertEqual(report["counts"]["qualification"], {"qualified": 2})
        self.assertEqual(len(self.search("cmdb_ci_appl")), 1)
        self.assertEqual(len(self.search("ci0002")), 1)

    def test_an_unretained_reference_has_no_bytes_and_is_reported_not_ingested(self):
        events = [fx.jira_event(1, 1, "EX-101", "Open", "2027-01-05T09:00:00Z")]
        for file in events[0]["files"]:
            file["retained"], file["path"] = False, None
        events[0]["_blobs"] = []
        self.stage(events)
        report = self.ingest()
        self.assertEqual((report["counts"]["files"], report["counts"]["events_without_text"]), (0, 1))
        self.assertEqual(report["counts"]["files_skipped"], {"unretained": 3})


class FailClosedTests(EvidenceCase):
    def test_a_missing_blob_refuses_the_whole_batch_before_any_write(self):
        manifest = self.stage(all_kinds())
        victim = manifest["events"][2]["files"][1]
        (self.batch / victim["path"]).unlink()
        self.assertRefused("batch_blob_missing")

    def test_a_tampered_or_resized_blob_refuses_the_whole_batch(self):
        manifest = self.stage(all_kinds())
        victim = self.batch / manifest["events"][1]["files"][1]["path"]
        victim.write_bytes(victim.read_bytes().replace(b"Invoice", b"Altered"))
        self.assertRefused("batch_blob_changed")
        victim.write_bytes(victim.read_bytes() + b" ")
        self.assertRefused("batch_blob_changed")

    def test_a_symlinked_blob_or_traversing_path_is_refused(self):
        manifest = self.stage(all_kinds())
        victim = self.batch / manifest["events"][0]["files"][2]["path"]
        data = victim.read_bytes()
        victim.unlink()
        outside = Path(self.temp.name) / "outside.json"
        outside.write_bytes(data)
        victim.symlink_to(outside)
        self.assertRefused("batch_blob_unsafe")

    def rewrite(self, change):
        """Rewrite batch.json with ``change(manifest)`` applied and a matching batch_id."""
        path = self.batch / evidence.MANIFEST
        manifest = json.loads(path.read_text())
        change(manifest)
        manifest["batch_id"] = evidence.batch_id(manifest)
        path.write_bytes(fx.canonical(manifest))

    def test_profile_audience_and_identity_mismatches_are_refused(self):
        self.stage(all_kinds())
        for code, kwargs in (("batch_profile_mismatch", {"profile": "other-program"}),
                             ("batch_audience_mismatch", {"audience": "other-audience"})):
            before = self.ledger_requests()
            arguments = {"profile": fx.PROFILE, "audience": fx.AUDIENCE, "actor": "evidence-runner", **kwargs}
            with self.assertRaises(IntakeError) as caught:
                evidence.ingest(self.root, self.batch, **arguments)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(self.ledger_requests(), before)
        self.rewrite(lambda m: m["events"][0].__setitem__("seq", 99))
        path = self.batch / evidence.MANIFEST
        raw = json.loads(path.read_text())
        raw["batch_id"] = "batch-" + "0" * 24
        path.write_bytes(fx.canonical(raw))
        self.assertRefused("batch_id_mismatch")

    def test_handling_stronger_than_the_floor_or_cui_is_refused(self):
        self.stage(all_kinds())
        self.rewrite(lambda m: m["events"][1]["handling"].update(source_scope="restricted"))
        self.assertRefused("batch_handling_exceeded")
        self.stage(all_kinds())
        self.rewrite(lambda m: m["events"][1]["handling"].update(markings=["EX-MARK"]))
        self.assertRefused("batch_handling_exceeded")
        self.stage(all_kinds())
        self.rewrite(lambda m: (m["handling_floor"].update(cui=True), m["events"][1]["handling"].update(cui=True)))
        self.assertRefused("cui_not_permitted")
        self.assertEqual(self.ingest(allow_cui=True)["counts"]["outcome"]["extracted"], 6)

    def test_malformed_manifests_are_refused(self):
        self.stage(all_kinds())
        for change in (lambda m: m.update(extra=1), lambda m: m.update(schema="collector.batch/v2"),
                       lambda m: m["events"][0].pop("receipt_id"),
                       lambda m: m["events"][0]["files"][0].update(path="blobs/sha256/zz/" + "0" * 64),
                       lambda m: m["events"][0].update(receipt_id="rcpt-short")):
            self.stage(all_kinds())
            self.rewrite(change)
            self.assertRefused("invalid_batch")
        (self.batch / evidence.MANIFEST).write_bytes(b'{"schema": "collector.batch/v1", "schema": 1}')
        self.assertRefused("invalid_json")
        (self.batch / evidence.MANIFEST).unlink()
        self.assertRefused("batch_unavailable")


class ContractTests(unittest.TestCase):
    def test_collector_declaration_is_closed_and_version_gated(self):
        good = fx.jira_event(1, 1, "EX-101", "Open", "2027-01-05T09:00:00Z")
        manifest = {"profile": fx.PROFILE, "producer": {"collector_id": fx.PRODUCER}}
        declared = evidence._declaration(manifest, {k: v for k, v in good.items() if k != "_blobs"}, "x")
        value = upload.descriptor(submission_id="cx-1", format_name="text", name="a.json", actor="a",
                                  reason="r", origin_kind="declared-remote", origin_system="jira",
                                  origin_locator="https://tracker.example.invalid/browse/EX-101",
                                  collector=declared)
        self.assertEqual(value["version"], 3)
        for bad in ({**declared, "extra": 1}, {**declared, "scan_completeness": "unknown"},
                    {**declared, "receipt_id": "D1"}, {**declared, "bindings": []},
                    {**declared, "handling": {"cui": 1, "markings": [], "source_scope": "internal"}}):
            with self.assertRaises(IntakeError) as caught:
                upload.descriptor(submission_id="cx-1", format_name="text", name="a.json", actor="a", reason="r",
                                  origin_kind="declared-remote", origin_system="jira", origin_locator="x",
                                  collector=bad)
            self.assertEqual(caught.exception.code, "invalid_origin")
        with self.assertRaises(IntakeError):
            upload.descriptor(submission_id="cx-1", format_name="text", name="a.json", actor="a", reason="r",
                              collector=declared)  # operator-supplied origin cannot be a Collector batch
        self.assertEqual(upload.descriptor(submission_id="s", format_name="text", name="a.txt", actor="a",
                                           reason="r")["version"], 1)


if __name__ == "__main__":
    unittest.main()



class InterimRetirementTests(EvidenceCase):
    """An interim publication retires what a newer revision replaced, atomically with its own selection."""

    REVISION = "Resolved: retries no longer duplicate the invoice line."

    def setUp(self):
        super().setUp()
        self.stage([fx.jira_event(1, 1, "EX-101", "Open", "2027-01-05T09:00:00Z"),
                    fx.jira_event(3, 2, "EX-102", "Open", "2027-01-05T10:00:00Z")])
        self.qualify()
        self.old = {s["receipt_id"]: s for s in self.selected()}
        self.stage([fx.jira_event(2, 5, "EX-101", "Done", "2027-01-08T09:00:00Z", correction_of=1,
                                  description=self.REVISION)])

    def served(self):
        """Paths of the published index's documents."""
        with contextlib.closing(index.readonly(self.root / INDEX)) as db:
            return {row[0] for row in db.execute("SELECT path FROM documents")}

    def interrupted(self, **extra):
        from tools.intake import cohort
        real = cohort._publish

        def publish(*args):
            real(*args)
            raise KeyboardInterrupt
        with unittest.mock.patch.object(cohort, "_publish", publish):
            with self.assertRaises(KeyboardInterrupt):
                self.qualify(publish_every=1, **extra)

    def test_an_interim_publication_never_serves_a_revision_beside_its_replacement(self):
        self.interrupted()  # replaced, interim-published, then aborted before the final publication
        paths = self.served()
        self.assertNotIn(self.old["D1"]["path"], paths)
        self.assertEqual({s["receipt_id"] for s in self.selected()}, {"D2", "D3"})
        self.assertIn(next(s for s in self.selected() if s["receipt_id"] == "D3")["path"], paths)

    def test_the_unaffected_document_stays_served_through_the_replacement(self):
        self.interrupted()
        self.assertIn(self.old["D2"]["path"], self.served())

    def test_a_completed_run_reports_the_retirement_once_and_serves_only_the_replacement(self):
        report, _ = self.qualify(publish_every=1)
        self.assertEqual(report["counts"]["retired_revisions"], 1)
        replacement = {s["path"] for s in self.selected() if s["receipt_id"] == "D3"}
        self.assertEqual({h["path"] for h in self.search("Resolved")}, replacement)
        self.assertNotIn(self.old["D1"]["path"], {h["path"] for h in self.search("duplicate invoice")})


class InBatchRetirementTests(EvidenceCase):
    """Revisions of one record inside a batch: retirement is final, counted once and never undone."""

    def revision(self, seq, number, status, correction_of=None, key="EX-101", **kw):
        return fx.jira_event(seq, number, key, status, f"2027-01-0{seq}T09:00:00Z", correction_of=correction_of,
                             description=f"Revision {seq} of {key}: unique{key.replace('-', '')}r{seq}.", **kw)

    def deselections(self):
        """Receipts each deselect apply call named, in order."""
        from tools.intake import deselect
        real, calls = deselect.deselect, []

        def spy(root, manifest, **kw):
            if kw.get("apply"):
                calls.append(list(kw["receipts"]))
            return real(root, manifest, **kw)
        return calls, unittest.mock.patch.object(deselect, "deselect", spy)

    def stop_at_final_publication(self, every):
        from tools.intake import cohort
        real, state = cohort._publish, {"n": 0}

        def publish(*args):
            state["n"] += 1
            if state["n"] > state["interim"]:
                raise KeyboardInterrupt
            return real(*args)
        state["interim"] = 0
        return state, unittest.mock.patch.object(cohort, "_publish", publish)

    def test_an_in_batch_replacement_is_retired_once_and_never_restored_before_an_interrupted_final_publication(self):
        self.stage([self.revision(1, 1, "Open"), self.revision(2, 2, "Done", correction_of=1)])
        calls, patched = self.deselections()
        state, stop = self.stop_at_final_publication(1)
        state["interim"] = 2  # both interim publications happen; the final one is interrupted
        with patched, stop:
            with self.assertRaises(KeyboardInterrupt):
                self.qualify(publish_every=1)
        self.assertEqual({s["receipt_id"] for s in self.selected()}, {"D2"})
        self.assertEqual(calls, [["D1"]])  # one deselection, however many publications ran

    def test_a_completed_run_counts_one_retirement_and_a_replay_adds_none(self):
        self.stage([self.revision(1, 1, "Open"), self.revision(2, 2, "Done", correction_of=1)])
        report, _ = self.qualify(publish_every=1)
        self.assertEqual(report["counts"]["retired_revisions"], 1)
        self.assertEqual({s["receipt_id"] for s in self.selected()}, {"D2"})
        calls, patched = self.deselections()
        with patched:
            again, _ = self.qualify(publish_every=1)
        self.assertEqual((calls, again["counts"]["retired_revisions"]), ([], 0))
        self.assertEqual({s["receipt_id"] for s in self.selected()}, {"D2"})

    def test_a_chain_of_three_with_an_unrelated_record_keeps_only_the_newest_in_two_slots(self):
        from tools.context_index import renditions
        self.stage([self.revision(1, 1, "Open"), self.revision(2, 2, "Done", correction_of=1),
                    self.revision(3, 3, "Closed", correction_of=2),
                    self.revision(4, 4, "Open", key="EX-102")])
        with unittest.mock.patch.object(renditions, "MAX_SELECTIONS", 2):
            report, _ = self.qualify(publish_every=1)
        selected = sorted(s["receipt_id"] for s in self.selected())
        self.assertEqual(selected, ["D3", "D4"])  # the replaced D1 and D2 never take a slot from D4
        self.assertEqual(report["counts"]["retired_revisions"], 2)
        self.assertEqual(report["counts"]["qualification"].get("qualified"), 2)

    def test_independent_replacements_in_separate_windows_are_all_counted(self):
        self.stage([self.revision(1, 1, "Open"), self.revision(2, 2, "Open", key="EX-102"),
                    self.revision(3, 3, "Done", correction_of=1), self.revision(4, 4, "Done", correction_of=2, key="EX-102")])
        report, _ = self.qualify(publish_every=1)  # D1 and D2 are retired in different windows
        self.assertEqual(report["counts"]["retired_revisions"], 2)
        self.assertEqual({s["receipt_id"] for s in self.selected()}, {"D3", "D4"})
