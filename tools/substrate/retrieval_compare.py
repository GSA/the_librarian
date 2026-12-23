"""Measured retrieval comparison and cited-passage scoring for the docbank parity evaluation (Kata batn).

``python -m tools.substrate.retrieval_compare --root ROOT --cases CASES [--passages FILE] [--hybrid]`` reads one
published selection (the index and docbank fence snapshot ``tools.substrate.parity`` reads) and scores the same
cases through ``local-lexical``, ``docbank-lexical`` and, only when ``--hybrid`` asks, ``docbank-hybrid``. It is
read-only, changes no retrieval mode or default, and prints one body-free JSON report: counts, rates and
milliseconds, never a path, locator, hash, query, claim or passage. ``tools.substrate.parity`` and its
document-level ``retrieval`` check are unchanged (this module reuses its probes, tolerances and cross-backend
case reduction).

- **Actual mode.** Each request is classified from what docbank reported (``retrieval_observe.mode_status``):
  ``verified``, ``fallback``, ``mixed``, ``degraded``, ``incomplete`` (hybrid coverage), ``failed`` or
  ``no-request``. A tier is ``verified`` only when every request, probes included, was; hybrid never passes
  unverified, whatever its numbers.
- **Absence** is lexical and behind the coverage check, in every report: the lexical tiers score it, the hybrid
  tier does not. It is ``correct``, ``incorrect`` (hits, or a wrong classification), ``refused`` (coverage or lane
  refusal; a refusal is never a pass and never an error) or ``error``.
- **Denominators.** The runner's own counts of known, absence and other cases, per tier errors, recall@10, hit@10,
  MRR, p50/p95 by tier and query type, the proposed 250 ms ordinary-keyword budget (known-item lexical queries)
  separate from the existing 2000 ms overall one.
- **Passages** (``--passages``, see ``retrieval_passages``): a claim is scored by reading the pinned section. Zero
  evaluated passages is ``unproven``, never a pass.

The report is evidence, not a decision: nothing is adopted or weakened. Exit status: 0 when every tier requested and
the passages pass, 1 when any fails or is unproven, 2 when an input is refused.
"""
import argparse
from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
import sys

from tools.context_index import context_index as index
from tools.evals import cases as case_file, runner
from tools.substrate import parity, parity_support as support, retrieval_observe as observed, retrieval_passages
from tools.substrate.errors import SubstrateFailure

SCHEMA = "librarian-retrieval-parity/1"
NOTICE = ("Counts, rates and milliseconds only. No document text, path, locator, hash, query or claim is recorded. "
          "Evidence for a reviewer: it adopts nothing and changes no retrieval mode, default or integrity check.")
CUTOFF = 10
KEYWORD_BUDGET_MS = 250.0
TIERS = {"local-lexical": ("local", observed.LEXICAL), "docbank-lexical": ("docbank", observed.LEXICAL),
         "docbank-hybrid": ("docbank", observed.HYBRID)}
RANKING = ("mrr", "hit_at_10", "recall_at_10")


def _section(values):
    return {"samples": len(values), "p50_ms": support.percentile(values, 0.5),
            "p95_ms": support.percentile(values, 0.95)}


def _absence_label(outcome):
    reasons = outcome["reasons"]
    return ("refused" if "absence-refused" in reasons else "error" if outcome["status"] == "error"
            else "correct" if outcome["status"] == "pass" else "incorrect")


def _outcome(seen, case):
    """The runner's outcome of one observation. An absence the backend refused is a failed case, not an error and
    never a pass, even for a case that names no absence classification."""
    if seen["failed"] is not None:
        return runner.errored(case, RuntimeError(seen["failed"]), seen["ms"])
    found = seen["found"]
    result = {"hits": [hit.record for hit in found.hits], "filtered": found.filtered, "absence": seen["absence"]}
    outcome = runner.score(case, result, seen["ms"])
    if seen["refusal"] is not None and case.get("expect_absent"):
        outcome.update(status="fail", reasons=["absence-refused"])
    return outcome


def run_tier(ctx, name, cases, options):
    """One tier's body-free measurement of ``cases`` (already reduced to documents and the cutoff)."""
    backend, mode = TIERS[name]
    retriever = getattr(ctx, backend)
    lexical = mode == observed.LEXICAL
    allowed = {path for path, *_ in ctx.selected()} - set(ctx.state.stale)
    scored, statuses, failures, refusals, degradations = [], Counter(), Counter(), Counter(), Counter()
    times = {"first": {}, "repeat": {}}
    leakage = 0
    for number in range(options["passes"]):
        for case in cases:
            kind = observed.kind(case)
            if kind == "absence" and not lexical:
                continue  # absence is answered by the lexical lane only
            seen = observed.observe(retriever, backend, case, mode, min_similarity=options.get("min_similarity"))
            times["first" if number == 0 else "repeat"].setdefault(kind, []).append(seen["ms"])
            statuses[seen["status"]] += 1  # every pass counts: a repeat that fell back is not verified
            degradations.update(seen["details"].get("degradations") or ())
            failures.update([seen["failed"]] if seen["failed"] else [])
            refusals.update([seen["refusal"]] if seen["refusal"] else [])
            if seen["found"] is not None:
                leakage += sum(hit.record["path"] not in allowed for hit in seen["found"].hits)
            if not number:  # ranking is scored once, on the first pass
                scored.append((case, _outcome(seen, case)))
    probes = [observed.observe(retriever, backend, case, mode, floor="exclude", absence=False,
                               min_similarity=options.get("min_similarity"))
              for case in cases[:support.BELOW_FLOOR_CASES] if lexical or observed.kind(case) != "absence"]
    statuses.update(seen["status"] for seen in probes)
    failures.update(seen["failed"] for seen in probes if seen["failed"])
    below_floor = sum(hit.record["confidence"]["level"] == "low" for seen in probes if seen["found"]
                      for hit in seen["found"].hits)
    totals = runner.aggregate([outcome for _, outcome in scored], [case for case, _ in scored])
    absence = Counter(_absence_label(outcome) for case, outcome in scored if observed.kind(case) == "absence")
    first = times["first"]
    everything = [value for values in first.values() for value in values]
    ordinary = first.get("known", []) if lexical else []
    result = {
        "backend": backend, "requested_mode": mode, "requests": dict(sorted(statuses.items())),
        "verified": bool(statuses) and set(statuses) <= ({"verified", "no-request"} if lexical else {"verified"}),
        "failure_codes": dict(sorted(failures.items())), "degradations": dict(sorted(degradations.items())),
        "scored_cases": totals["cases"], "known_item_cases": totals["known_item_cases"],
        "absence_cases": totals["absence_cases"], "errors": totals["errors"],
        "hit_at_10": totals["hit_at_k"], "recall_at_10": totals["recall_at_k"], "mrr": totals["mrr"],
        "absence_accuracy": totals["absence_accuracy"] if lexical else None,
        "absence": {"lane": observed.LEXICAL, "scored_by_this_tier": lexical,
                    **{label: absence.get(label, 0) for label in ("correct", "incorrect", "refused", "error")},
                    "refusal_codes": dict(sorted(refusals.items()))},
        "must_not_violations": totals["must_not_violations"], "leakage": leakage, "below_floor": below_floor,
        "probe_failures": sum(seen["failed"] is not None for seen in probes),
        "confidence_cases": totals["confidence_cases"], "confidence_match_rate": totals["confidence_match_rate"],
        "p50_ms": support.percentile(everything, 0.5), "p95_ms": support.percentile(everything, 0.95),
        "latency": {"overall": _section(everything),
                    "by_query_type": {kind: _section(values) for kind, values in sorted(first.items())},
                    "repeat_passes": {kind: _section(values) for kind, values in sorted(times["repeat"].items())}},
        "ordinary_keyword": _section(ordinary),
    }
    return result


def judge(name, tier, baseline, tolerance):
    """The tier's failures (names, empty when none) and its status: ``pass``, ``fail`` or ``unproven`` (nothing
    known-item to score is never a pass). Hybrid is compared on ranking only: absence is the lexical lane's."""
    if not tier["known_item_cases"] or not baseline["known_item_cases"]:
        return ["no-known-item-cases"], "unproven"
    names = RANKING + (() if name == "docbank-hybrid" else ("absence_accuracy",))
    failures = support.compare(baseline, tier, tolerance, names)
    if tier["confidence_cases"] and tier["confidence_match_rate"] != 1.0:  # a required confidence label was wrong
        failures.append("confidence-mismatch")
    tier["metrics_within_tolerance"] = not failures  # what the numbers alone would say, whatever the mode was
    if not tier["verified"]:
        failures.append("mode-not-verified")
    return failures, ("fail" if failures else "pass")


def keyword_budget(tier, budget):
    """The proposed ordinary-keyword budget on known-item lexical searches, reported apart from the overall gate
    (``within`` is None without samples; hybrid has none)."""
    section = tier["ordinary_keyword"]
    return {"budget_ms": budget, **section, "within": None if not section["samples"] else section["p95_ms"] <= budget}


def run(ctx, cases, *, passages=(), hybrid=False, tolerance=None, passes=1, min_similarity=None,
        keyword_ms=KEYWORD_BUDGET_MS, enforce_keyword=False):
    """The report of one published selection through the requested tiers."""
    tolerance = {**parity.TOLERANCE, **(tolerance or {})}
    options = {"passes": max(1, passes), "min_similarity": min_similarity}
    names = ["local-lexical", "docbank-lexical"] + (["docbank-hybrid"] if hybrid else [])
    reduced = [{**parity._crossable(case), "k": min(case["k"], CUTOFF)} for case in cases]
    tiers = {name: run_tier(ctx, name, reduced, options) for name in names}
    baseline = tiers["local-lexical"]
    for name, tier in tiers.items():
        failures, status = judge(name, tier, baseline, tolerance)
        budget = keyword_budget(tier, keyword_ms)
        if enforce_keyword and budget["within"] is not True and name.endswith("lexical"):
            failures, status = [*failures, "keyword-budget" if budget["within"] is False else "keyword-unmeasured"], "fail"
        tier.update(failures=failures, status=status, keyword_budget=budget, keyword_budget_enforced=enforce_keyword,
                    overall_budget_ms=tolerance["p95_budget_ms"],
                    within_overall_budget=None if tier["p95_ms"] is None else tier["p95_ms"] <= tolerance["p95_budget_ms"])
    kinds = Counter(observed.kind(case) for case in cases)
    report = {"schema": SCHEMA, "notice": NOTICE,
              "denominators": {"cases": len(cases), "known": kinds["known"], "absence": kinds["absence"],
                               "other": kinds["other"], "cutoff": CUTOFF},
              "selection": {"documents": len(ctx.selected()), "stale": len(ctx.state.stale),
                            "pending": len(ctx.state.pending)},
              "tolerance": tolerance, "hybrid": "requested" if hybrid else "not-requested", "tiers": tiers}
    cited = retrieval_passages.evaluate(ctx, list(passages), {name: TIERS[name] for name in names}, tolerance, options)
    report["passages"] = cited
    report["status"] = ("pass" if all(tier["status"] == "pass" for tier in tiers.values())
                        and cited["status"] == "pass" else
                        "unproven" if any(tier["status"] == "unproven" for tier in tiers.values())
                        or cited["status"] == "unproven" else "fail")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m tools.substrate.retrieval_compare",
                                     description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--cases", required=True, help="tools.evals cases file")
    parser.add_argument("--passages", type=Path, help="librarian-passage-cases/1 file (private; holds claims)")
    parser.add_argument("--hybrid", action="store_true", help="also measure docbank hybrid (never the default)")
    parser.add_argument("--min-similarity", type=float, help="hybrid similarity floor sent to docbank")
    parser.add_argument("--passes", type=int, default=1, help="searches per case; later passes report as repeats")
    parser.add_argument("--keyword-budget-ms", type=float, default=KEYWORD_BUDGET_MS,
                        help="proposed p95 budget of ordinary known-item keyword searches (reported either way)")
    parser.add_argument("--enforce-keyword-budget", action="store_true",
                        help="a lexical tier over the keyword budget (or without samples) fails; default: report only")
    parser.add_argument("--profile", help="docbank retrieval profile (default: config/docbank.local.json)")
    parser.add_argument("--tolerance", action="append", default=[], metavar="METRIC=VALUE")
    parser.add_argument("--out", type=Path, help="Also write the report here, owner-only")
    args = parser.parse_args(argv)
    try:
        tolerance = {}
        for item in args.tolerance:
            name, _, value = item.partition("=")
            if name not in parity.TOLERANCE:
                raise ValueError("--tolerance takes METRIC=VALUE for one of: " + ", ".join(parity.TOLERANCE))
            tolerance[name] = float(value)
        document, _ = case_file.read(case_file.cases_path(args.root, args.cases))
        passages = []
        if args.passages:
            passages = retrieval_passages.validate(json.loads(args.passages.read_text(encoding="utf-8")))
        ctx = parity.open_context(args.root, profile=args.profile)
        with closing(ctx.connection):
            report = run(ctx, document["cases"], passages=passages, hybrid=args.hybrid, tolerance=tolerance,
                         passes=args.passes, min_similarity=args.min_similarity, keyword_ms=args.keyword_budget_ms,
                         enforce_keyword=args.enforce_keyword_budget)
    except (SubstrateFailure, index.IndexError_, case_file.EvalError, OSError, ValueError, KeyError) as error:
        print(f"retrieval_compare: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.out:
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
    sys.stdout.write(text)
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
