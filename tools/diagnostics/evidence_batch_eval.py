#!/usr/bin/env python3
"""Synthetic before/after eval for Collector evidence batch intake (Kata 29rb).

Builds invented multi-revision ``collector.batch/v1`` batches in temporary instances, runs them through
``tools.intake.evidence`` with a fake reviewer (no network, no real data) and prints aggregate counts only:

* ``false_not_indexed``: omission-lookup answers ``not-indexed`` for a record a selected revision serves;
* ``qualified_count``: runs whose reported ``qualified`` count equals the revisions selected from the batch;
* ``unsettled_acknowledged``: unsettled runs (reviewer error, full selection manifest, narrowed review)
  that still named an acknowledge cursor;
* ``mislabelled_origin``: sidecars that say ``declared-remote`` for an event declared ``local-path``;
* ``malformed``: malformed batches that were refused whole, accepted anyway, or left a partial write;
* ``older_after_newer``: cases where an older revision is qualified or replayed after its correction is selected,
  and how many left more than one revision of the record selected.

Run it against two checkouts with ``--tree`` (for example an ``origin/main`` worktree and this branch):

    python3 tools/diagnostics/evidence_batch_eval.py --tree CHECKOUT
"""
import argparse
import contextlib
import json
from pathlib import Path
import sys
import tempfile
import unittest.mock

METRICS = ("not_indexed", "qualified", "ack", "origin", "malformed", "older_after_newer")
MANIFEST = "config/selection.local.json"
POLICY = "config/standing-policy.local.json"
DONE = "Resolved: retries no longer duplicate the invoice line."


class Lab:
    """One temporary instance plus a staged-batch directory."""

    def __init__(self, base):
        from tests import evidence_fixtures as fx
        from tools.catalog import catalog_store as catalog
        from tools.intake import evidence, store
        from tools.review_events import event_store
        self.fx, self.evidence, self.store = fx, evidence, store
        self.root, self.batch = Path(base) / "instance", Path(base) / "batch"
        self.root.mkdir()
        store.initialize(self.root)
        catalog.initialize(self.root)
        event_store.initialize(self.root)
        (self.root / "config").mkdir(parents=True)
        (self.root / "config/policy.local.json").write_text(json.dumps({"audience": "authorized-local"}))
        (self.root / "documents").mkdir()
        (self.root / "documents/context.md").write_text("# Context\nSynthetic context.\n")

    def jira(self, seq, number, status, *, of=None, text=None, issue="EX-101"):
        extra = {"description": text} if text else {}
        return self.fx.jira_event(seq, number, issue, status, "2027-01-%02dT09:00:00Z" % (5 + number),
                                  correction_of=of, **extra)

    def stage(self, events):
        return self.fx.write(self.batch, events)

    def transport(self, refuse=(), fail=()):
        def call(model, messages):
            from tools.intake import model_review
            body = messages[-1]["content"]
            if any(token in body for token in fail):
                raise model_review.TransportError("http-500")
            payload = json.loads(body)
            records = [] if any(token in body for token in refuse) else [r["i"] for r in payload["records"]]
            reply = {"decision": "accept", "inspected_records": records,
                     "inspected_warnings": [w["ref"] for w in payload["warnings"]], "contradictions": [],
                     "missing_evidence": [], "explanation": "Inspected all records against standing policy."}
            return {"content": json.dumps(reply), "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        return call

    def qualify(self, transport=None, **extra):
        return self.evidence.qualify(
            self.root, self.batch, profile=self.fx.PROFILE, audience=self.fx.AUDIENCE, actor="eval-runner",
            policy_path=POLICY, manifest=MANIFEST, model="eval-model", transport=transport or self.transport(),
            context=["documents/context.md"], **extra)

    def selected(self):
        path = self.root / MANIFEST
        return json.loads(path.read_text())["renditions"] if path.is_file() else []


@contextlib.contextmanager
def lab():
    with tempfile.TemporaryDirectory() as base:
        yield Lab(base)


def lookups(lab_, relatives):
    """Count lookup answers that say ``not-indexed`` for a path or receipt a selection serves."""
    from tools.intake import omissions
    selected = lab_.selected()
    false = 0
    for relative in relatives:
        false += omissions.lookup(lab_.root, renditions=selected, path=relative)["status"] == "not-indexed"
    for rendition in selected:
        false += omissions.lookup(lab_.root, renditions=selected, receipt=rendition["receipt_id"])["status"] == "not-indexed"
    return false, len(relatives) + len(selected)


def not_indexed():
    """False ``not-indexed`` answers after a later revision fails review (across runs and within one batch)."""
    false = asked = 0
    with lab() as l:  # a later run whose revision is not qualified, over a selected ancestor
        l.stage([l.jira(1, 1, "Open")])
        l.qualify()
        l.stage([l.jira(2, 5, "Done", of=1, text="Unreviewable revision text.")])
        l.qualify(l.transport(refuse=("Unreviewable",)))
        found = lookups(l, ["EX-101/EX-101.ticket.json"])
        false, asked = false + found[0], asked + found[1]
    with lab() as l:  # one batch whose newer revision is not qualified
        l.stage([l.jira(1, 1, "Open"), l.jira(2, 5, "Done", of=1, text="Unreviewable revision text.")])
        l.qualify(l.transport(refuse=("Unreviewable",)))
        found = lookups(l, ["EX-101/EX-101.ticket.json"])
        false, asked = false + found[0], asked + found[1]
    return {"false_not_indexed": false, "answers": asked}


def qualified():
    """Runs whose reported qualified count equals the revisions of the batch that are selected."""
    runs = accurate = 0
    with lab() as l:
        windows = ([l.jira(1, 1, "Open"), l.jira(2, 5, "Done", of=1, text=DONE)],  # first window, replayed once
                   None,
                   [l.jira(2, 5, "Done", of=1, text=DONE), l.jira(3, 6, "Closed", of=5, text="Closed: fixed.")])
        for events in windows:
            if events is not None:
                l.stage(events)
            report = l.qualify()
            ids = {e["receipt_id"] for e in report["entries"]}
            served = len([r for r in l.selected() if r["receipt_id"] in ids])
            runs += 1
            accurate += report["counts"]["qualification"].get("qualified", 0) == served
    return {"runs": runs, "accurate": accurate}


def ack():
    """Unsettled runs, and how many of them still named an acknowledge cursor."""
    from tools.context_index import renditions
    unsettled = acknowledged = 0
    with lab() as l:  # a reviewer error
        l.stage([l.jira(1, 1, "Open"), l.jira(2, 2, "Open", issue="EX-102")])
        report = l.qualify(l.transport(fail=("EX-102",)))
        unsettled += 1
        acknowledged += report["counts"]["acknowledge"] is not None
    with lab() as l:  # a replacement held by a full selection manifest
        l.stage([l.jira(1, 1, "Open")])
        l.qualify()
        l.stage([l.jira(2, 5, "Done", of=1, text=DONE)])
        with unittest.mock.patch.object(renditions, "MAX_SELECTIONS", 1):
            report = l.qualify()
        unsettled += 1
        acknowledged += report["counts"]["acknowledge"] is not None
    with lab() as l:  # a review narrowed to one receipt
        l.stage([l.jira(1, 1, "Open"), l.jira(2, 2, "Open", issue="EX-102")])
        first = l.evidence.ingest(l.root, l.batch, profile=l.fx.PROFILE, audience=l.fx.AUDIENCE,
                                  actor="eval-runner")["entries"][0]["receipt_id"]
        report = l.qualify(receipts=[first])
        unsettled += 1
        acknowledged += report["counts"]["acknowledge"] is not None
    return {"unsettled_runs": unsettled, "acknowledged": acknowledged}


def origin():
    """Sidecars that declare a remote origin for an event the batch declared as a local path."""
    events = 1
    labelled = refused = 0
    for kind in ("local-path",):
        with lab() as l:
            event = l.jira(1, 1, "Open")
            event["origin"]["kind"] = kind
            l.stage([event])
            try:
                report = l.evidence.ingest(l.root, l.batch, profile=l.fx.PROFILE, audience=l.fx.AUDIENCE,
                                           actor="eval-runner")
            except l.evidence.IntakeError:
                refused += 1
                continue
            for entry in report["entries"]:
                sidecar = json.loads((l.root / entry["original"]).with_name("submission.json").read_bytes())
                labelled += sidecar["origin"]["kind"] == "declared-remote"
    return {"local_path_events": events, "labelled_declared_remote": labelled, "batches_refused": refused}


def malformed():
    """Malformed batches: refused whole, accepted anyway, or partly written."""
    cases = {
        "changed-fields-not-a-list": lambda m: m["events"][1].update(changed_fields="all"),
        "empty-attachment-id": None,
        "oversized-locator": lambda m: m["events"][1]["origin"].update(locator="https://x.example.invalid/" + "a" * 2100),
        "control-character-system": lambda m: m["events"][1]["origin"].update(system="jira\x07"),
        "empty-upstream-version": lambda m: m["events"][1].update(upstream_version=""),
        "non-text-bytes": None,
    }
    refused = accepted = partial = 0
    for name, change in cases.items():
        with lab() as l:
            events = [l.jira(1, 1, "Open"), l.jira(2, 2, "Open", issue="EX-102")]
            if name == "empty-attachment-id":
                events[1] = l.fx.servicenow_event(
                    2, 2, "kb_knowledge", "kb0001", {"number": "KB1", "short_description": "Reissue"},
                    "2027-01-07T09:00:00Z", markdown="# Reissue\n\nSteps.\n", attachments=[("d.png", b"\x89PNG")])
                change = lambda m: m["events"][1]["files"][-1].update(attachment_id="")  # noqa: E731
            if name == "non-text-bytes":
                events[1] = l.fx.event(
                    2, 2, "servicenow", "servicenow", "incident/x", "2027-01-07T09:00:00Z", "v1",
                    [l.fx.Blob("rendition:structured-record", "x.record.json", "application/json", b"\xff\xfe\x00")],
                    locator="https://itsm.example.invalid/x", correction_of=None, complete=True, instance=None)
            l.stage(events)
            path = l.batch / l.evidence.MANIFEST
            manifest = json.loads(path.read_text())
            if change is not None:
                change(manifest)
                manifest["batch_id"] = l.evidence.batch_id(manifest)
                path.write_bytes(l.fx.canonical(manifest))
            before = len(l.store.correlation_ids(l.root))
            try:
                report = l.evidence.ingest(l.root, l.batch, profile=l.fx.PROFILE, audience=l.fx.AUDIENCE,
                                           actor="eval-runner")
                failed = any(e["outcome"] != "extracted" for e in report["entries"])
            except Exception:  # noqa: BLE001 - any refusal counts; the writes below decide the class
                report, failed = None, True
            wrote = len(l.store.correlation_ids(l.root)) > before
            if report is None and not wrote:
                refused += 1
            elif failed:
                partial += 1
            else:
                accepted += 1
    return {"batches": len(cases), "refused_whole": refused, "accepted": accepted, "partial_writes": partial}


def older_after_newer():
    """Selections of one record's revisions after v1 is qualified or replayed once v2 is selected."""
    cases = double = 0
    with lab() as l:  # v1 never qualified (reviewer error), v2 selected, v1 replayed
        l.stage([l.jira(1, 1, "Open")])
        l.qualify(l.transport(fail=("EX-101",)))
        l.stage([l.jira(2, 5, "Done", of=1, text=DONE)])
        l.qualify()
        l.stage([l.jira(1, 1, "Open")])
        l.qualify()
        cases += 1
        double += len(l.selected()) > 1
    with lab() as l:  # v1 ingested only, v2 qualified, then v1 qualified
        l.stage([l.jira(1, 1, "Open")])
        l.evidence.ingest(l.root, l.batch, profile=l.fx.PROFILE, audience=l.fx.AUDIENCE, actor="eval-runner")
        l.stage([l.jira(2, 5, "Done", of=1, text=DONE)])
        l.qualify()
        l.stage([l.jira(1, 1, "Open")])
        l.qualify()
        cases += 1
        double += len(l.selected()) > 1
    return {"cases": cases, "records_with_several_selected": double}


def run(selected):
    table = {"not_indexed": not_indexed, "qualified": qualified, "ack": ack, "origin": origin,
             "malformed": malformed, "older_after_newer": older_after_newer}
    return {name: table[name]() for name in selected}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--tree", type=Path, default=Path(__file__).resolve().parents[2],
                        help="checkout whose tools package is measured")
    parser.add_argument("--metrics", default=",".join(METRICS), help="comma list of: " + ", ".join(METRICS))
    args = parser.parse_args(argv)
    chosen = [m for m in args.metrics.split(",") if m]
    if not chosen or set(chosen) - set(METRICS):
        parser.error("unknown metric")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from _harness import use_tree
    use_tree(args.tree)
    print(json.dumps({"tree": args.tree.resolve().name, "results": run(chosen)}, indent=1, sort_keys=True))


if __name__ == "__main__":
    main()
