"""Durable intake of Collector structured evidence batches (``collector.batch/v1``; Kata 97fv).

``the_collector`` stages a bounded window of its change feed as ``batch.json`` plus digest-named blobs
(Jira normalized tickets, ServiceNow records and knowledge articles, CMDB JSON, every revision). This module
reads such a directory offline (it opens no network connection and never writes it) and carries each
retained text file through the supported upload, extraction, standing-review and selection path, so a
structured record is a retained original with a hash-pinned ``submission.json`` sidecar, never trusted
because the Collector staged it.

* **Fail closed, before any write.** The manifest must be strict JSON with closed fields, name the expected
  profile and audience, hash to its ``batch_id``, keep every event inside the declared handling floor
  (CUI only with ``allow_cui``) and list only blobs that exist, have the stated length and SHA-256. Every
  planned upload descriptor is built and validated, and every planned file is checked as strict UTF-8 text,
  in ``load``. Any refusal raises before the ledger, catalog or retained copies change.
* **Exact bindings.** Each ingested file is submitted with the manifest's SHA-256 as ``expected_sha256``.
  The version 3 sidecar (``origin.collector``) records the Collector receipt, its ``correction_of`` receipt,
  upstream effective time versus ``observed_at``, scan completeness, handling and every file binding
  (role, attachment ID, SHA-256, length, retained) of the event, including attachments and files this
  module does not extract.
* **Revisions.** A receipt's ``correction_of`` becomes the upload ``correction_of`` of the same file role, a
  ``version-of`` chain; an intermediate revision with no registered file (an unretained reference) is
  followed through the batch's own events to the newest registered ancestor. When a newer revision
  qualifies, the older selected ones are deselected (with evidence) before publication, so retrieval serves
  the latest and reports the older as superseded (``superseded`` in ``counts.qualification``).
* **Declared remote origins only.** The sidecar says ``declared-remote``, which names a remote system and
  locator, so an event whose origin kind is ``local-path`` or ``operator-supplied`` refuses the whole batch
  (``batch_origin_unsupported``) rather than being relabelled. Locators are recorded unchanged.
* **Partial scans are low confidence.** An event with ``scan_completeness`` ``partial`` gives its documents the
  ``partial-scan`` confidence reason; nothing is dropped. A selection manifest at capacity holds a
  replacement pending, keeps the older revision selected and counts it in
  ``replacements_held_for_capacity``; free room with ``cohort deselect`` and rerun.
* **Replay.** Identities derive from the receipt, never from the batch or the clock, so replaying a batch (or
  an overlapping one) changes nothing. The report names the sequence to acknowledge
  (``collector changes ack``) only when every event is durably registered and, for ``qualify``, settled: a
  transport error, a manifest at capacity or a ``--receipts``/``--max-parts`` narrowing withholds it
  (``counts.unsettled`` names why) and ``main`` exits 1.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

from tools.durable import sha256_file
from . import cohort, cohort_ingest, deselect, runner, standing, store, upload
from .contracts import IntakeError, LedgerBusy, decode, require

SCHEMA = "collector.batch/v1"
MANIFEST = "batch.json"
MANIFEST_LIMIT = 64 * 1024 * 1024
FORMAT = "text"
REASON = "Collector evidence batch; registered bytes only, not extraction review or qualification."
SOURCE_RANK = {"public": 0, "internal": 1, "restricted": 2}
STRUCTURED = ("rendition:normalized-ticket", "rendition:structured-record")
PROSE = "rendition:markdown"
TICKET = "rendition:normalized-ticket"
ARTIFACT = "artifact"
TOP = {"schema", "batch_id", "producer", "profile", "audience", "consumer", "handling_floor", "window",
       "scan_completeness", "events"}
EVENT = {"seq", "observed_at", "upstream_effective_at", "upstream_key", "origin", "upstream_version",
         "receipt_id", "correction_of", "classification", "changed_fields", "changed_sections",
         "scan_completeness", "handling", "files"}
ORIGIN = {"connector", "kind", "system", "instance", "upstream_id", "locator"}
HANDLING = {"cui", "markings", "detected_banner", "source_scope"}
FILE = {"role", "filename", "mime", "sha256", "byte_length", "retained", "path"}
LEDGER_ATTEMPTS = runner.BUSY_RETRIES
PREFLIGHT_ACTOR = "batch-preflight"
TEXT_LIMIT = upload.FORMATS[FORMAT][1]


def batch_id(manifest):
    """The ``batch_id`` the Collector derives: SHA-256 of the canonical body without it (first 24 hex)."""
    body = {key: value for key, value in manifest.items() if key != "batch_id"}
    raw = (json.dumps(body, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    return "batch-" + hashlib.sha256(raw).hexdigest()[:24]


def _invalid(condition, code="invalid_batch"):
    require(condition, code)


def _word(value):
    return isinstance(value, str) and bool(value)


def _handling(value, floor=False):
    _invalid(isinstance(value, dict) and set(value) == (HANDLING - {"detected_banner"} if floor else HANDLING))
    _invalid(type(value["cui"]) is bool and value["source_scope"] in SOURCE_RANK
             and isinstance(value["markings"], list)
             and all(isinstance(m, str) and m for m in value["markings"]))


def _file(item):
    _invalid(isinstance(item, dict) and FILE <= set(item) <= FILE | {"attachment_id"})
    _invalid(all(isinstance(item[k], str) and item[k] for k in ("role", "filename", "mime"))
             and isinstance(item["sha256"], str) and re.fullmatch(r"[a-f0-9]{64}", item["sha256"])
             and type(item["byte_length"]) is int and item["byte_length"] >= 0
             and type(item["retained"]) is bool and (item["path"] is None) == (not item["retained"])
             and ("attachment_id" not in item or _word(item["attachment_id"])))
    if item["retained"]:
        _invalid(item["path"] == "blobs/sha256/%s/%s" % (item["sha256"][:2], item["sha256"]))


def _event(item, window):
    _invalid(isinstance(item, dict) and set(item) == EVENT)
    _invalid(type(item["seq"]) is int and window[0] <= item["seq"] <= window[1])
    _invalid(isinstance(item["origin"], dict) and set(item["origin"]) == ORIGIN
             and item["origin"]["kind"] in ("declared-remote", "local-path", "operator-supplied")
             and all(isinstance(item["origin"][k], str) and item["origin"][k]
                     for k in ("connector", "system", "upstream_id", "locator"))
             and (item["origin"]["instance"] is None or _word(item["origin"]["instance"])))
    _invalid(re.fullmatch(upload.RECEIPT_ID.pattern, item["receipt_id"] or "") is not None)
    _invalid(item["correction_of"] is None or re.fullmatch(upload.RECEIPT_ID.pattern, str(item["correction_of"])))
    _invalid(re.fullmatch(upload.UPSTREAM_KEY.pattern, str(item["upstream_key"])) is not None)
    _invalid(item["classification"] in ("initial", "identical", "trivial", "material")
             and item["scan_completeness"] in ("complete", "partial"))
    _invalid(re.fullmatch(upload.TIMESTAMP.pattern, str(item["observed_at"])) is not None
             and (item["upstream_effective_at"] is None
                  or re.fullmatch(upload.TIMESTAMP.pattern, str(item["upstream_effective_at"]))))
    _invalid(item["upstream_version"] is None or _word(item["upstream_version"]))
    _invalid(all(isinstance(item[k], list) and all(_word(v) for v in item[k])
                 for k in ("changed_fields", "changed_sections")))
    _handling(item["handling"])
    _invalid(isinstance(item["files"], list) and item["files"])
    for file in item["files"]:
        _file(file)
    # A Collector sidecar is a declared remote identity; a local path or operator-supplied name is not one.
    require(item["origin"]["kind"] == "declared-remote", "batch_origin_unsupported")


def _check(manifest, profile, audience, allow_cui):
    """Validate the manifest's shape, identity, handling and window; raise ``IntakeError`` (code) on any refusal."""
    _invalid(isinstance(manifest, dict) and set(manifest) == TOP and manifest["schema"] == SCHEMA)
    _invalid(isinstance(manifest["batch_id"], str) and manifest["batch_id"] == batch_id(manifest), "batch_id_mismatch")
    _invalid(isinstance(manifest["producer"], dict) and set(manifest["producer"]) == {"product", "collector_id"}
             and _word(manifest["producer"]["product"]) and re.fullmatch(upload.COLLECTOR_ID.pattern, str(manifest["producer"]["collector_id"])))
    _invalid(all(isinstance(manifest[k], str) and manifest[k] for k in ("profile", "audience", "consumer")))
    require(manifest["profile"] == profile, "batch_profile_mismatch")
    require(manifest["audience"] == audience, "batch_audience_mismatch")
    window = manifest["window"]
    _invalid(isinstance(window, dict) and set(window) == {"from_seq", "to_seq"}
             and all(type(window[k]) is int and window[k] >= 1 for k in window)
             and window["from_seq"] <= window["to_seq"])
    _invalid(manifest["scan_completeness"] in ("complete", "partial") and isinstance(manifest["events"], list))
    floor = manifest["handling_floor"]
    _handling(floor, floor=True)
    require(allow_cui or not floor["cui"], "cui_not_permitted")
    seqs = []
    for item in manifest["events"]:
        _event(item, (window["from_seq"], window["to_seq"]))
        seqs.append(item["seq"])
        handling = item["handling"]
        require(SOURCE_RANK[handling["source_scope"]] <= SOURCE_RANK[floor["source_scope"]]
                and (floor["cui"] or not handling["cui"])
                and set(handling["markings"]) <= set(floor["markings"]), "batch_handling_exceeded")
        require(allow_cui or not handling["cui"], "cui_not_permitted")
    _invalid(seqs == sorted(set(seqs)))
    return manifest


def _blob(directory, file):
    """The retained file's path after checking it is a symlink-free regular file of the stated length and hash."""
    path = (Path(directory) / file["path"]).absolute()
    require(".." not in Path(file["path"]).parts and not any(p.is_symlink() for p in (path, *path.parents)),
            "batch_blob_unsafe")
    try:
        info = path.lstat()
        require(path.is_file() and info.st_size == file["byte_length"], "batch_blob_changed")
        require(sha256_file(path) == file["sha256"], "batch_blob_changed")
    except FileNotFoundError as error:
        raise IntakeError("batch_blob_missing") from error
    except OSError as error:
        raise IntakeError("batch_blob_unsafe") from error
    return path


def _preflight(directory, manifest, actor):
    """Refuse, before any write, a planned file ``register`` could not submit.

    Builds the exact upload descriptor of every file ``plan`` chooses (the same validation ``upload`` applies:
    ASCII printable text fields within their limits, a valid upload name, a non-empty upstream version or
    attachment ID) and checks the retained bytes are strict UTF-8 text within the upload limit. A refusal
    keeps the upload code (``invalid_origin``, ``invalid_name``, ``type_mismatch``, ``input_budget``).
    """
    for event in manifest["events"]:
        for file in plan(event)[0]:
            value = _descriptor(manifest, event, file, actor, None)
            upload.check_type(upload.read_file(Path(directory) / file["path"], TEXT_LIMIT), FORMAT, value["name"])


def load(directory, *, profile, audience, allow_cui=False, actor=PREFLIGHT_ACTOR):
    """The validated manifest of the batch in ``directory``. Reads every retained blob; writes nothing."""
    directory = Path(directory).absolute()
    try:
        raw = upload.read_file(directory / MANIFEST, MANIFEST_LIMIT)
    except IntakeError as error:
        raise IntakeError("batch_unavailable" if error.code == "missing_input" else error.code) from error
    manifest = _check(decode(raw), profile, audience, allow_cui)
    for item in manifest["events"]:
        for file in item["files"]:
            if file["retained"]:
                _blob(directory, file)
    _preflight(directory, manifest, actor)
    return manifest


def plan(event):
    """``(chosen, skipped)`` for one event: the files to ingest and ``[(file, reason)]`` left out.

    Normalized records (``rendition:normalized-ticket`` and ``rendition:structured-record``) and knowledge
    Markdown are ingested. A Markdown rendition next to a normalized ticket repeats it and is left out. An
    event with neither ingests its JSON artifact (for example a CMDB record). Attachments are bound in the
    sidecar but not extracted here; an unretained file (a federated reference) has no bytes to ingest.
    """
    files = event["files"]
    roles = {f["role"] for f in files}
    chosen, skipped = [], []
    for file in files:
        role = file["role"]
        if not file["retained"]:
            skipped.append((file, "unretained"))
        elif role in STRUCTURED or (role == PROSE and TICKET not in roles):
            chosen.append(file)
        elif role == PROSE:
            skipped.append((file, "duplicate-rendition"))
        else:
            skipped.append((file, "attachment" if role == "attachment" else "not-selected"))
    if not chosen:
        fallback = [f for f, why in skipped if f["role"] == ARTIFACT and f["mime"] == "application/json"
                    and why == "not-selected"]
        chosen = fallback
        skipped = [(f, why) for f, why in skipped if f not in fallback]
    return chosen, skipped


def submission_id(profile, receipt, file):
    key = "\0".join((profile, receipt, file["role"], file.get("attachment_id", "")))
    return "cx-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def _declaration(manifest, event, file_id):
    handling = event["handling"]
    return {
        "profile": manifest["profile"], "producer": manifest["producer"]["collector_id"], "seq": event["seq"],
        "receipt_id": event["receipt_id"], "correction_of": event["correction_of"],
        "upstream_key": event["upstream_key"], "upstream_id": event["origin"]["upstream_id"], "role": file_id,
        "classification": event["classification"], "observed_at": event["observed_at"],
        "upstream_effective_at": event["upstream_effective_at"],
        "scan_completeness": event["scan_completeness"],
        "handling": {"cui": handling["cui"], "markings": sorted(handling["markings"]),
                     "source_scope": handling["source_scope"]},
        "bindings": [{"role": f["role"], "attachment_id": f.get("attachment_id"), "sha256": f["sha256"],
                      "byte_length": f["byte_length"], "retained": f["retained"]} for f in event["files"]]}


def _descriptor(manifest, event, file, actor, parent):
    origin = event["origin"]
    name = cohort_ingest.submission(file["filename"], manifest["profile"], FORMAT)["name"]
    return upload.descriptor(
        submission_id=submission_id(manifest["profile"], event["receipt_id"], file), format_name=FORMAT,
        name=name, actor=actor, reason=REASON, correction_of=parent, origin_kind="declared-remote",
        origin_system=origin["system"], origin_locator=origin["locator"],
        origin_version=event["upstream_version"], expected_sha256=file["sha256"],
        collector=_declaration(manifest, event, file["role"]))


def _ancestor(root, by_receipt, profile, event, file):
    """The submission ID of the newest registered earlier revision of ``file``'s role, or None.

    Follows ``correction_of`` from the event through the batch's own events, so a revision with no
    registered file of that role (an unretained reference) does not break the chain to the older one.
    """
    receipt, seen = event["correction_of"], set()
    while receipt is not None and receipt not in seen:
        seen.add(receipt)
        candidate = submission_id(profile, receipt, file)
        if upload.ledger_request(root, upload.correlation(candidate)) is not None:
            return candidate
        receipt = by_receipt.get(receipt, {}).get("correction_of")
    return None


def _lineage(root, correlation):
    """Catalog receipt IDs of every earlier revision above ``correlation`` in its upload correction chain."""
    found = []
    request = upload.ledger_request(root, correlation)
    while request is not None and request["correction_of"] is not None:
        parent = upload.ledger_request(root, request["correction_of"])
        if parent is None:
            break
        found.extend(r["id"] for r in upload.submit_records(parent) if r["kind"] == "receipt")
        request = parent
    return found


def _descendants(root, correlation):
    """Catalog receipt IDs of every later revision of ``correlation`` (the requests that correct it)."""
    found, pending = [], [correlation]
    while pending:
        with store.locked(root) as c:
            children = [row[0] for row in c.execute(
                "SELECT correlation_id FROM requests WHERE correction_of=?", (pending.pop(),))]
        for child in children:
            pending.append(child)
            found.extend(r["id"] for r in upload.submit_records(upload.ledger_request(root, child))
                         if r["kind"] == "receipt")
    return found


def _register(root, directory, manifest, event, file, actor, heads, by_receipt):
    # ``relative`` names the record in the omissions lookup (``record_qualification`` keys rows by it).
    entry = {"relative": event["origin"]["upstream_id"] + "/" + file["filename"],
             "seq": event["seq"], "collector_receipt": event["receipt_id"], "role": file["role"],
             "upstream_key": event["upstream_key"], "format": FORMAT, "sha256": file["sha256"],
             "bytes": file["byte_length"], "scan_completeness": event["scan_completeness"]}
    for _ in range(LEDGER_ATTEMPTS):
        try:
            parent = _ancestor(root, by_receipt, manifest["profile"], event, file)
            value = _descriptor(manifest, event, file, actor, parent)
            entry.update(submission_id=value["submission_id"], name=value["name"])
            ack = upload.submit(root, Path(directory) / file["path"], value)
            outcome = cohort_ingest.finish(root, entry, ack, {}, actor, heads)
            break
        except LedgerBusy:
            entry["conflicts"] = entry.get("conflicts", 0) + 1
        except IntakeError as error:
            outcome = cohort_ingest._receipt_refused(error)
            break
    else:
        outcome = dict(cohort_ingest.BUSY_FAILURE)
    entry.update(outcome)
    if entry.get("outcome") == "extracted":
        entry["supersedes"] = _lineage(root, upload.correlation(entry["submission_id"]))
    return entry


def ingest(root, directory, *, profile, audience, actor, allow_cui=False):
    """Register and extract the batch's text records; return body-free ``counts`` and per-file ``entries``.

    Nothing is reviewed, selected or published. Every refusal of the batch as a whole happens in ``load``,
    before any write; a per-file failure is reported with its stage and code and the other files proceed.
    """
    root = Path(root).resolve()
    manifest = load(directory, profile=profile, audience=audience, allow_cui=allow_cui, actor=actor)
    heads = store.Heads()
    by_receipt = {e["receipt_id"]: e for e in manifest["events"]}
    entries, skipped, unplanned = [], {}, 0
    for event in manifest["events"]:
        chosen, left = plan(event)
        for _, reason in left:
            skipped[reason] = skipped.get(reason, 0) + 1
        unplanned += not chosen
        for file in chosen:
            entries.append(_register(root, directory, manifest, event, file, actor, heads, by_receipt))
    counts = cohort_ingest._counts([], entries)
    # Anything but an extracted file (failed, or changed since the batch was read) blocks acknowledgment.
    failed = [e for e in entries if e["outcome"] != "extracted"]
    counts.update(
        batch_id=manifest["batch_id"], window=manifest["window"], events=len(manifest["events"]),
        events_without_text=unplanned, files_skipped=dict(sorted(skipped.items())),
        partial_events=sum(e["scan_completeness"] == "partial" for e in manifest["events"]),
        revisions=sum(e["correction_of"] is not None for e in manifest["events"]),
        acknowledge=None if failed else {"profile": profile, "consumer": manifest["consumer"],
                                         "seq": manifest["window"]["to_seq"]})
    counts["files"] = len(entries)
    return {"counts": counts, "entries": entries}


def qualify(root, directory, *, profile, audience, actor, allow_cui=False, **options):
    """``ingest`` the batch, then review, select and publish it like a cohort (``cohort.qualify_ingested``).

    A revision that qualifies retires the older selected revisions of the same record in the same
    publication (deselection with review-event evidence); one that does not qualify leaves them selected.
    """
    root = Path(root).resolve()
    require(options.get("context"), "context_required")
    cohort._check_options(options.get("concurrency", 1), options.get("initial_concurrency"),
                          options.get("inspected_form", "list"), options.get("deferred", "hold"))
    cohort._validate_inputs(root, options["policy_path"], options["manifest"], options["context"],
                            options.get("index_path", cohort.DEFAULT_INDEX), options["model"])
    report = ingest(root, directory, profile=profile, audience=audience, actor=actor, allow_cui=allow_cui)
    manifest_name = options["manifest"]

    def supersede(entry):
        entry.update(qualification="superseded", review_code="superseded-in-batch")
        for key in ("review_status", "transport_code", "superseded_event"):
            entry.pop(key, None)

    def served_newer(entry, selected):
        """True when a selected later revision of ``entry``'s record exists (a replay of an older window)."""
        return bool(selected & set(_descendants(root, upload.correlation(entry["submission_id"]))))

    def selected_receipts():
        return {r["receipt_id"] for r in cohort._manifest_renditions(root, manifest_name)}

    # A revision a selected newer one already replaced (the older window of a batch is replayed, or reviewed
    # late) is never reviewed or selected again: ``qualify_ingested`` skips ``superseded`` entries.
    if (root / manifest_name).is_file():
        selected = selected_receipts()
        for entry in report["entries"]:
            if entry.get("outcome") == "extracted" and served_newer(entry, selected):
                supersede(entry)

    retired = set()  # receipts this run actually deselected, across every interim window and the final pass

    def retire_selections():
        """Deselect the revisions the batch's qualified (or selected newer) revisions replaced and mark their
        entries ``superseded``, so reconciliation never restores them and no later pass retires them twice.
        Returns every replaced receipt, retired now or earlier."""
        entries = report["entries"]
        qualified = [e for e in entries if e.get("qualification") == "qualified"]
        selected = selected_receipts()
        older = {receipt for e in qualified for receipt in e.get("supersedes", ())}
        # A batch revision that is selected while a selected newer one exists loses its selection too.
        older |= {e["receipt_id"] for e in entries if e.get("outcome") == "extracted" and e["receipt_id"] in selected
                  and served_newer(e, selected)}
        older = sorted(older, key=lambda r: int(r[1:]))
        # Only a receipt still selected is deselected (a replay or a later window finds it already gone).
        live = [receipt for receipt in older if receipt in selected]
        if live:
            deselect.deselect(root, manifest_name, actor=actor, receipts=live, apply=True,
                              reason="Superseded by a newer Collector revision")
            retired.update(set(live) - selected_receipts())
        report["counts"]["retired_revisions"] = len(retired)
        # A revision of this batch that a qualified newer one replaced is ``superseded``, never counted as
        # qualified or left as a pending-review omission, whether it was retired now or on a replay.
        for entry in entries:
            if entry.get("outcome") == "extracted" and entry.get("receipt_id") in older:
                supersede(entry)
        return set(older)

    def retire_interim(_):
        if (root / manifest_name).is_file():
            retire_selections()

    def retire(_):
        entries = report["entries"]
        retire_selections()
        selected = selected_receipts()
        # A revision that did not qualify while an older one is still selected leaves the record served by
        # that older one: it must not write an omission row over the record's path.
        for entry in entries:
            if (entry.get("outcome") == "extracted" and entry.get("qualification") not in ("qualified", "superseded")
                    and selected & set(entry.get("supersedes", ()))):
                entry["ancestor_selected"] = True
    done = cohort.qualify_ingested(root, report, system=profile, before_publish=retire,
                                   retire_interim=retire_interim, **options)
    counts = done["counts"]
    counts.setdefault("retired_revisions", 0)
    # A manifest at capacity holds a replacement pending (``selection-capacity``) and keeps the older
    # revision selected; it is counted so the operator can free room (``cohort deselect``) and rerun.
    counts["replacements_held_for_capacity"] = sum(
        e.get("review_code") == "selection-capacity" and bool(e.get("supersedes")) for e in done["entries"])
    unsettled = _unsettled(done)
    if unsettled:
        counts["acknowledge"] = None
    counts["unsettled"] = unsettled
    return done


def _unsettled(report):
    """Why a qualified batch still has work to rerun (sorted codes); acknowledging it would lose that work."""
    counts, entries = report["counts"], report["entries"]
    reasons = {
        "transport-errors": bool(counts.get("transport_errors")),
        "selection-capacity": bool(counts["selection_capacity"]["entries"] or counts["replacements_held_for_capacity"]),
        "parts-deferred": bool(counts.get("parts_deferred")),
        "publication-failed": not counts.get("published"),
        "not-in-receipts": any(e.get("review_code") == "not-in-receipts" for e in entries)}
    return sorted(reason for reason, found in reasons.items() if found)


def _parser():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0], allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("ingest", "qualify"):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument("--root", required=True, type=Path)
        command.add_argument("--batch", required=True, type=Path, help="directory holding batch.json and blobs/")
        command.add_argument("--profile", required=True, help="the profile the batch must name")
        command.add_argument("--audience", required=True, help="the audience the batch must name")
        command.add_argument("--actor", required=True)
        command.add_argument("--allow-cui", action="store_true", help="accept a batch that carries CUI")
        command.add_argument("--report", type=Path, help="private (0600) per-file report")
        if name == "qualify":
            cohort._model_options(command, models_required=True, deferred="hold")
            command.add_argument("--context", action="append", dest="context")
            command.add_argument("--index", default=cohort.DEFAULT_INDEX, dest="index_path")
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        common = dict(profile=args.profile, audience=args.audience, actor=args.actor, allow_cui=args.allow_cui)
        if args.command == "ingest":
            report = ingest(args.root, args.batch, **common)
        else:
            report = qualify(
                args.root, args.batch, policy_path=args.policy_path, manifest=args.manifest,
                model=cohort.reviewing_model(args.root, args.policy_path, args.model),
                transport=cohort._transport(args.models_config), context=args.context,
                index_path=args.index_path, concurrency=args.concurrency, adaptive=not args.no_adaptive,
                initial_concurrency=args.initial_concurrency, inspected_form=args.inspected_form,
                deferred=args.deferred, **cohort._narrowing(args), **common)
    except (IntakeError, standing.CatalogUnavailable) as error:
        print(json.dumps({"error": error.code}), file=sys.stderr)
        return 2
    if args.report:
        cohort._write_private(args.report, report)
    summary = {"counts": report["counts"]}
    for key in ("usage", "throughput"):
        if key in report:
            summary[key] = report[key]
    print(json.dumps(summary, sort_keys=True))
    return 1 if report["counts"]["acknowledge"] is None or report["counts"].get("transport_errors") else 0


if __name__ == "__main__":
    sys.exit(main())
