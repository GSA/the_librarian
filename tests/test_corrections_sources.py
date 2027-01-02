"""Durable corrections and promotions cite pinned external sources directly (Kata 2302)."""

from tools.review_events import corrections, contradictions
from tools.review_events.review_events import ReviewError

from tests import test_corrections as base
from tests.test_corrections_lookup import StoreCase

COMMIT = "service-a@" + "c" * 40 + ":src/handler.py#L40-L62"
EXTERNAL = {"code_commit": COMMIT, "cloud_runtime": "snapshot-2026-11-02", "collector_receipt": "rcpt-0042"}


def external(kind, ref):
    return {"type": kind, "receipt_id": None, "locator": ref, "question": None, "answer": None,
            "answered_by": None, "answered_on": None}


class ExternalSources(StoreCase):
    def test_each_external_source_type_is_recorded_and_shown_without_a_dummy_question(self):
        for number, (kind, ref) in enumerate(EXTERNAL.items()):
            made = self.record(f"req-{number}", source=external(kind, ref))["correction_ids"][0]
            self.assertEqual(corrections.read(self.root).by_id[made]["source"]["locator"], ref)
        piece = self.get()["pieces"][0]
        self.assertEqual({entry["source"]["type"] for entry in piece["corrections"]}, set(EXTERNAL))
        self.assertIn("Source: service-a@", str(piece["confidence"]))

    def test_an_unpinned_or_malformed_external_reference_is_refused(self):
        for kind, ref in (("code_commit", "service-a@main:src/handler.py"),
                          ("code_commit", "service-a@" + "c" * 40 + ":src/a.py#L9-L2"),
                          ("cloud_runtime", "two words"), ("collector_receipt", None)):
            with self.assertRaises(ReviewError, msg=(kind, ref)):
                self.record("req-bad", source=external(kind, ref))
        with self.assertRaisesRegex(ReviewError, "no receipt or question fields"):
            self.record("req-q", source={**external("code_commit", COMMIT), "answer": "x"})

    def test_a_promotion_cites_the_contradicting_external_source_directly(self):
        contradictions.initialize(self.root)
        source = self.get()["pieces"][0]["source_hash"]
        proposed = contradictions.append(self.root, [{
            "locator": "documents/policy.md#retention-policy", "claim": base.CLAIM, "source_hash": source,
            "authority_relation": "supersedes-stale-doc",
            "source": {"kind": "code_commit", "ref": COMMIT, "observed_at": "2026-11-02T12:00:00Z",
                       "observed_behavior": "Retention is 90 days."}}], "agent:pi", "req-p1", None)
        identifier = proposed["entry_ids"][0]
        done = contradictions.promote(
            self.root, identifier, {"kind": "dispute", "summary": "Code keeps them 90 days.", "source": None},
            "operator:test", "req-p2", "Confirmed against the commit.")
        record = corrections.read(self.root).by_id[done["correction_id"]]
        self.assertEqual(record["source"], external("code_commit", COMMIT))

    def test_a_store_holding_external_sources_backs_up_and_verifies(self):
        self.record("req-1", source=external("code_commit", COMMIT))
        snapshot = corrections.backup(self.root)
        verified = corrections.verified_snapshot(snapshot["snapshot"])
        self.assertEqual(verified["records"], 1)
