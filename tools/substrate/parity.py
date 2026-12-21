"""The rebuild-and-compare parity gate for flipping an instance to the docbank backends (Kata 8v3h).

``python -m tools.substrate.parity --root ROOT --cases CASES`` runs every check once, on both backends, from the
same catalog and the same published index, and prints one body-free JSON report: counts, rates, milliseconds and
pass/fail, never a path, locator, hash, query or passage. It writes nothing but the report (optionally ``--out``,
owner-only) and changes no catalog, vault or setting. A missing input is a failed check, not a skipped one.

The checks and the port each one stands for:

- ``identity`` (document store): every selected rendition's original is bound to docbank with the pinned hash; the
  audit finds no hash mismatch; no selection member is unbound.
- ``anchors`` (retriever): every stored citation (claim-correction targets, plus the pins in ``--citations``) is
  resolved by both backends. Docbank must resolve it to text that holds the cited claim, or fail closed
  (``missing`` or ``stale``). Tier counts are reported; a bind to text that does not hold the claim is a wrong bind.
- ``corrections`` (retriever): the number of open corrections is unchanged and none that resolves locally is
  ``missing`` in docbank (it would become ``locator-missing``).
- ``retrieval`` (retriever): the ``tools.evals`` cases scored on both backends. Cross-backend, a locator
  expectation is scored by its document (local anchors are line records, docbank's are heading sections). Docbank
  must be within the stated tolerances of local and inside the latency budget, with no leakage and no hit below
  the confidence floor.
- ``extraction`` (extractor): every format the local extractor can run is claimed by docbank, and a sample of
  retained originals read by both has equal normalized text and equal confidence-reason counts.
- ``backup`` (backup): a split backup named by ``--backup`` verifies, with its vault part read back.

``decision`` is ``flip`` when every check passes, ``flip-except:<port>`` when the failing checks all belong to one
port (the single per-capability exception: keep that port ``local`` in ``config/substrate.local.json``) and
``hold`` otherwise.
"""
import argparse
from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
import random
import re
import sys
import time

from tools.context_index import context_index as index, corrections, snapshot as published
from tools.context_index.integrity import IntegrityMismatch
from tools.evals import cases as case_file, runner
from tools.substrate import docbank_snapshot, identity_map, registry
from tools.substrate.errors import REFUSED, SubstrateFailure

SCHEMA = "librarian-parity/1"
NOTICE = "Counts and rates only. No document text, path, locator, hash or query is recorded."
CHECKS = {"identity": "document_store", "anchors": "retriever", "corrections": "retriever", "retrieval": "retriever",
          "extraction": "extractor", "backup": "backup"}
# Stated before any run; a caller may tighten or loosen them, and the report records what it used.
TOLERANCE = {"mrr": 0.02, "recall_at_k": 0.01, "hit_at_k": 0.01, "absence_accuracy": 0.0, "p95_budget_ms": 2000.0}
SAMPLE = 25
BELOW_FLOOR_CASES = 200
WORDS = re.compile(r"[\W_]+")  # Unicode-aware: letters and numbers of any script survive


def _normal(text):
    return " ".join(WORDS.sub(" ", text.lower().replace("\\", "")).split())


def _holds(text, claim):
    """True when ``text`` contains ``claim``; a claim with nothing left after normalization proves nothing."""
    wanted = _normal(claim)
    return bool(wanted) and wanted in _normal(text)


def _percentile(values, fraction):
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(fraction * len(ordered)))], 3) if ordered else None


def _rate(numerator, denominator):
    return round(numerator / denominator, 6) if denominator else None


class Context:
    """The shared read of one instance: the published index, both retrievers, both extractors and the bank."""

    def __init__(self, root, connection, state, db, local, docbank, store, extractors):
        self.root, self.connection, self.state, self.db = root, connection, state, db
        self.local, self.docbank, self.store, self.extractors = local, docbank, store, extractors

    def selected(self):
        """``[(path, source artifact id, source sha256, receipt id)]`` of every selected rendition."""
        found = []
        for path, payload in self.connection.execute("SELECT path,payload FROM rendition_documents ORDER BY path"):
            source = json.loads(payload)["source"]
            found.append((path, source["artifact_id"], source["sha256"], source["receipt_id"]))
        return found


# -- identity -------------------------------------------------------------------------------------------------

def identity(ctx):
    selected = ctx.selected()
    rows = {row["artifact_id"]: row for row in identity_map.bindings(ctx.root, backend_kind="docbank")}
    bound = sum(1 for _, artifact, sha, receipt in selected if artifact in rows
                and rows[artifact]["receipt_id"] == receipt and rows[artifact]["source_sha256"] == sha
                and rows[artifact]["backend_blob_sha256"] == sha)
    _, mismatches, audited = identity_map.audit(ctx.root, ctx.store, limit=0)
    try:
        docbank_snapshot.derive(ctx.root, ctx.connection, "00000000-0000-4000-8000-000000000000")
        derivable = True
    except SubstrateFailure:
        derivable = False
    result = {"qualified_versions": len(selected), "bound": bound,
              "percent_bound": _rate(100 * bound, len(selected)), "hash_mismatches": mismatches,
              "bindings_audited": audited, "unbound_selection_members": len(selected) - bound,
              "snapshot_derivable": derivable}
    result["pass"] = bool(selected) and bound == len(selected) and mismatches == 0 and derivable
    return result


# -- anchors and corrections ------------------------------------------------------------------------------------

def _stored(ctx):
    snapshot = corrections.load(ctx.root)
    if snapshot is None:
        return None, []
    opening = corrections._store().OPENING
    return snapshot, [record for record in snapshot.records if record["kind"] in opening]


def _citations(ctx, extra):
    """``[{locator, claim}]``: the claim-correction targets and the pins a caller names."""
    snapshot, records = _stored(ctx)
    found = [{"locator": r["target"]["locator"], "claim": r["target"]["claim"]} for r in records]
    found += [{"locator": item["locator"], "claim": item.get("claim")} for item in extra]
    return found


def _section_text(retriever, locator):
    packet = retriever.get(locator, max_chars=200000, format="full")
    return " ".join(piece["text"] for piece in packet.get("pieces", ()))


def _resolve(retriever, citation):
    """The backend's resolution. A refusal (``refused``: the locator names nothing indexed) is the fail-closed
    answer; an outage or an integrity failure is not an answer and propagates, so the check fails."""
    try:
        return retriever.resolve(citation["locator"], claim=citation["claim"])
    except SubstrateFailure as error:
        if error.code != REFUSED:
            raise
        return {"status": "missing", "tier": None}


def _tier(found):
    return found["tier"] if found["status"] == "resolved" else found["status"]


def anchors(ctx, extra=()):
    citations = _citations(ctx, extra)
    local_tiers, docbank_tiers = Counter(), Counter()
    same = closed = wrong = unverified = checked = 0
    for citation in citations:
        before, after = _resolve(ctx.local, citation), _resolve(ctx.docbank, citation)
        local_tiers[_tier(before)] += 1
        docbank_tiers[_tier(after)] += 1
        if after["status"] != "resolved":
            closed += 1
            continue
        if citation["claim"] is not None:  # the cited text must hold the claim
            checked += 1
            try:
                holds = _holds(_section_text(ctx.docbank, after["resolved_locator"]), citation["claim"])
            except SubstrateFailure as error:
                if error.code != REFUSED:  # an outage is a failed check; a locator that reads nothing is a wrong bind
                    raise
                holds = False
            wrong += not holds
            same += holds
        elif before["status"] == "resolved" and before["content_sha256"] == after["content_sha256"]:
            same += 1  # no claim to check: the same section text, by the grammar's own hash
        else:  # nothing says docbank's section is the one cited, so it is not accepted
            unverified += 1
    result = {"citations": len(citations), "same_text": same, "failed_closed": closed, "wrong_binds": wrong,
              "unverified": unverified, "claim_checked": checked, "local_tiers": dict(local_tiers),
              "docbank_tiers": dict(docbank_tiers)}
    result["pass"] = wrong == 0 and unverified == 0 and same + closed == len(citations)
    return result


def corrections_check(ctx):
    snapshot, records = _stored(ctx)
    opened = [record for record in records if snapshot.status(record) == "open"]
    moved = resolvable = 0
    for record in opened:
        citation = {"locator": record["target"]["locator"], "claim": record["target"]["claim"]}
        if _resolve(ctx.local, citation)["status"] == "resolved":
            resolvable += 1
            moved += _resolve(ctx.docbank, citation)["status"] != "resolved"
    result = {"active_corrections": len(opened), "active_corrections_docbank": len(opened) - moved,
              "locator_missing_after_flip": moved, "resolvable_locally": resolvable}
    result["pass"] = moved == 0
    return result


# -- retrieval ----------------------------------------------------------------------------------------------------

def _crossable(case):
    """The case with locator expectations reduced to their documents, so both backends score the same target."""
    case = dict(case)
    if case.get("expect_locators"):
        documents = [item.partition("#")[0] for item in case.pop("expect_locators")]
        case["expect_paths"] = list(dict.fromkeys([*case.get("expect_paths", []), *documents]))
    return case


def _score(ctx, retriever, cases):
    outcomes = []
    for case in cases:
        begin = time.perf_counter()
        try:
            result = index.search(ctx.connection, case["query"], case["k"], case.get("path"), root=ctx.root,
                                  low_confidence=case.get("low_confidence", "include"), retriever=retriever)
            outcomes.append(runner.score(case, result, (time.perf_counter() - begin) * 1000))
        except (index.IndexError_, SubstrateFailure) as error:
            outcomes.append(runner.errored(case, error, (time.perf_counter() - begin) * 1000))
    return outcomes, runner.aggregate(outcomes, cases)


def _hits(retriever, case, failed, **filters):
    """The hits of one probe search; a backend refusal is counted in ``failed`` (a probe that could not run proved
    nothing) and is not an empty result."""
    try:
        return retriever.search(case["query"], limit=case["k"], filters={"path": case.get("path"), **filters}).hits
    except SubstrateFailure:
        failed.append(case["id"])
        return ()


def _below_floor(retriever, cases, failed):
    """Low-confidence hits that an ``exclude`` search returned."""
    return sum(hit.record["confidence"]["level"] == "low" for case in cases[:BELOW_FLOOR_CASES]
               for hit in _hits(retriever, case, failed, confidence="exclude"))


def _leakage(ctx, retriever, cases, failed):
    """Hits from a document that is not a selected, current member of the published index."""
    allowed = {path for path, *_ in ctx.selected()} - set(ctx.state.stale)
    return sum(hit.record["path"] not in allowed for case in cases for hit in _hits(retriever, case, failed))


def retrieval(ctx, cases, tolerance):
    cases = [_crossable(case) for case in cases]
    side = {}
    for name, retriever in (("local", ctx.local), ("docbank", ctx.docbank)):
        outcomes, totals = _score(ctx, retriever, cases)
        durations = [outcome["duration_ms"] for outcome in outcomes]
        failed = []
        side[name] = {"cases": totals["cases"], "errors": totals["errors"], "mrr": totals["mrr"],
                      "hit_at_k": totals["hit_at_k"], "recall_at_k": totals["recall_at_k"],
                      "absence_cases": totals["absence_cases"], "absence_accuracy": totals["absence_accuracy"],
                      "must_not_violations": totals["must_not_violations"],
                      "leakage": _leakage(ctx, retriever, cases, failed),
                      "below_floor": _below_floor(retriever, cases, failed), "probe_failures": len(failed),
                      "p50_ms": _percentile(durations, 0.5), "p95_ms": _percentile(durations, 0.95)}
    local, docbank = side["local"], side["docbank"]
    failures = []
    for name in ("mrr", "hit_at_k", "recall_at_k", "absence_accuracy"):
        if local[name] is not None and (docbank[name] is None or docbank[name] < local[name] - tolerance[name]):
            failures.append(name)
    if (docbank["leakage"] or docbank["below_floor"] or docbank["must_not_violations"] or docbank["errors"]
            or docbank["probe_failures"] > local["probe_failures"]):
        failures.append("leakage-or-floor")
    if docbank["p95_ms"] is None or docbank["p95_ms"] > tolerance["p95_budget_ms"]:
        failures.append("p95-budget")
    result = {"tolerance": dict(tolerance), "local": local, "docbank": docbank, "failures": failures}
    result["pass"] = bool(cases) and not failures
    return result


# -- extraction ---------------------------------------------------------------------------------------------------

def _equivalent(first, second):
    """Equal normalized text; text with nothing to normalize is equal only when it is identical."""
    found = _normal(first)
    return found == _normal(second) if found else first == second


def extraction(ctx, sample=SAMPLE, seed=1):
    local, docbank = ctx.extractors
    runnable = sorted(name for name in local.capabilities() if local.available(name) is None)
    claimed = set(docbank.capabilities())
    unclaimed = {name: docbank.available(name) or "not-claimed" for name in runnable if name not in claimed}
    rows = [row for row in identity_map.bindings(ctx.root, backend_kind="docbank") if row["rendition_path"] is None]
    random.Random(seed).shuffle(rows)
    compared = equal = reasons_equal = unreadable = 0
    by_format = Counter()
    for row in rows[:sample]:
        name = Path(identity_map.pin_of(ctx.root, row["artifact_id"])["path"]).name
        raw = identity_map.read_verified(ctx.root, ctx.store, row["backend_version_id"])
        detected = local.detect(raw, name=name).format
        if detected not in claimed or detected not in runnable:
            continue
        version = ctx.store.get_version(row["backend_version_id"])
        try:
            mine = local.extract(version, raw, format=detected, name=name)
            theirs = docbank.published(version, raw, format=detected, name=name)
        except SubstrateFailure:
            unreadable += 1
            continue
        compared += 1
        by_format[detected] += 1
        equal += _equivalent(local.text(mine), docbank.text(theirs))
        reasons_equal += sorted(mine.confidence_reasons) == sorted(theirs.confidence_reasons)
    result = {"formats_local_runs": len(runnable), "formats_docbank_claims": len(claimed & set(runnable)),
              "formats_not_claimed_by_docbank": unclaimed, "sampled": compared, "unreadable_by_docbank": unreadable,
              "text_equivalent": equal, "reasons_equal": reasons_equal, "compared_by_format": dict(by_format)}
    result["pass"] = (not unclaimed and compared > 0 and unreadable == 0 and equal == compared
                      and reasons_equal == compared)
    return result


# -- backup -------------------------------------------------------------------------------------------------------

def backup(ctx, prefix, options):
    if prefix is None:
        return {"run": False, "pass": False}
    try:
        report = registry.backup("docbank", root=ctx.root, **options).verify(Path(prefix))
    except SubstrateFailure as error:
        return {"run": True, "failure": error.code, "pass": False}
    vault = report.get("vault") or {}
    problems = (vault.get("verified") or {}).get("problems")
    return {"run": True, "searchable_restore_ready": report["searchable_restore_ready"], "vault_part": bool(vault),
            "vault_problems": problems,
            "pass": bool(report["searchable_restore_ready"]) and bool(vault) and problems == 0}


# -- the gate -----------------------------------------------------------------------------------------------------

def decide(checks):
    failing = [name for name, found in checks.items() if not found["pass"]]
    if not failing:
        return "flip", []
    ports = sorted({CHECKS[name] for name in failing})
    return (f"flip-except:{ports[0]}" if len(ports) == 1 else "hold"), failing


def _guarded(check, *arguments):
    """One check's result; a check that cannot finish (a backend refusal, a read that fails its hash) is a failed
    check that names only the exception type, never the whole gate's crash and never a pass."""
    try:
        return check(*arguments)
    except (SubstrateFailure, IntegrityMismatch, index.IndexError_, OSError, KeyError, ValueError) as error:
        return {"error": getattr(error, "code", type(error).__name__), "pass": False}


def run(ctx, cases, *, citations=(), backup_prefix=None, backup_options=None, tolerance=None, sample=SAMPLE):
    tolerance = {**TOLERANCE, **(tolerance or {})}
    checks = {"identity": _guarded(identity, ctx), "anchors": _guarded(anchors, ctx, citations),
              "corrections": _guarded(corrections_check, ctx),
              "retrieval": _guarded(retrieval, ctx, cases, tolerance),
              "extraction": _guarded(extraction, ctx, sample),
              "backup": _guarded(backup, ctx, backup_prefix, backup_options or {})}
    decision, failing = decide(checks)
    return {"schema": SCHEMA, "notice": NOTICE, "decision": decision, "failing": failing, "checks": checks}


def open_context(root, *, docbank_options=None, profile=None, layout=None):
    """The context over the published index of ``root`` (the caller closes ``connection``). The docbank settings
    come from the instance's ``config/docbank.local.json`` unless ``docbank_options`` (``url``, ``api_key``)
    overrides them."""
    root = Path(root)
    options = dict(docbank_options or {})
    manifest, config, checksum, db = published.resolve(root)
    connection = index.readonly(db)
    reader = published.Reader(root, manifest, db, config, checksum, connection=connection)
    state = reader.begin()
    named = {"profile": profile} if profile else {}
    local = registry.retriever("local", connection=connection, root=root, config=state.config)
    docbank = registry.retriever("docbank", connection=connection, root=root, config=state.config, db=db,
                                 state=state, **named, **options)
    store = registry.document_store("docbank", root=root, **options)
    extractors = (registry.extractor("local", root=root),
                  registry.extractor("docbank", root=root, **named, **({"layout": layout} if layout else {}),
                                     **options))
    return Context(root, connection, state, db, local, docbank, store, extractors)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m tools.substrate.parity", description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--cases", required=True, help="tools.evals cases file")
    parser.add_argument("--citations", type=Path,
                        help="JSON list of {locator, claim?}: pins to resolve besides the correction targets")
    parser.add_argument("--backup", type=Path, help="Prefix of a split backup to verify (the r40f drill's output)")
    parser.add_argument("--sample", type=int, default=SAMPLE, help="Originals read by both extractors")
    parser.add_argument("--profile", help="docbank processing profile (default: config/docbank.local.json)")
    parser.add_argument("--layout", choices=("docbank", "local"))
    parser.add_argument("--tolerance", action="append", default=[], metavar="METRIC=VALUE")
    parser.add_argument("--out", type=Path, help="Also write the report here, owner-only")
    args = parser.parse_args(argv)
    try:
        tolerance = {}
        for item in args.tolerance:
            name, _, value = item.partition("=")
            if name not in TOLERANCE:
                raise ValueError("--tolerance takes METRIC=VALUE for one of: " + ", ".join(TOLERANCE))
            tolerance[name] = float(value)
        document, _ = case_file.read(case_file.cases_path(args.root, args.cases))
        citations = json.loads(args.citations.read_text(encoding="utf-8")) if args.citations else []
        ctx = open_context(args.root, profile=args.profile, layout=args.layout)
        with closing(ctx.connection):
            report = run(ctx, document["cases"], citations=citations, backup_prefix=args.backup,
                         tolerance=tolerance, sample=args.sample)
    except (SubstrateFailure, index.IndexError_, case_file.EvalError, OSError, ValueError, KeyError) as error:
        print(f"parity: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.out:
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
    sys.stdout.write(text)
    return 0 if report["decision"] != "hold" else 1


if __name__ == "__main__":
    sys.exit(main())
