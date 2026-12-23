"""Small pieces the parity gate's checks share (Kata 8v3h, batn): text equivalence, rates, percentiles, the
leakage and below-floor probes and the local-versus-docbank comparison. Nothing here reads a document body into
a report."""
import re

from tools.substrate.errors import SubstrateFailure

BELOW_FLOOR_CASES = 200
WORDS = re.compile(r"[\W_]+")  # Unicode-aware: letters and numbers of any script survive


def normal(text):
    return " ".join(WORDS.sub(" ", text.lower().replace("\\", "")).split())


def holds(text, claim):
    """True when ``text`` contains ``claim``; a claim with nothing left after normalization proves nothing."""
    wanted = normal(claim)
    return bool(wanted) and wanted in normal(text)


def percentile(values, fraction):
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(fraction * len(ordered)))], 3) if ordered else None


def rate(numerator, denominator):
    return round(numerator / denominator, 6) if denominator else None


def hits(retriever, case, failed, **filters):
    """The hits of one probe search; a backend refusal is counted in ``failed`` (a probe that could not run proved
    nothing) and is not an empty result."""
    try:
        return retriever.search(case["query"], limit=case["k"], filters={"path": case.get("path"), **filters}).hits
    except SubstrateFailure:
        failed.append(case["id"])
        return ()


def below_floor(retriever, cases, failed, **filters):
    """Low-confidence hits that an ``exclude`` search returned."""
    return sum(hit.record["confidence"]["level"] == "low" for case in cases[:BELOW_FLOOR_CASES]
               for hit in hits(retriever, case, failed, confidence="exclude", **filters))


def leakage(ctx, retriever, cases, failed, **filters):
    """Hits from a document that is not a selected, current member of the published index."""
    allowed = {path for path, *_ in ctx.selected()} - set(ctx.state.stale)
    return sum(hit.record["path"] not in allowed for case in cases for hit in hits(retriever, case, failed, **filters))


def compare(local, docbank, tolerance, names=("mrr", "hit_at_k", "recall_at_k", "absence_accuracy")):
    """Names of the ways ``docbank`` is worse than ``local`` beyond the stated tolerances (empty: within them).
    A metric may be named ``<tolerance key>`` or ``<anything>_at_10`` for ``<anything>_at_k``."""
    failures = []
    for name in names:
        allowed = tolerance[name.replace("_at_10", "_at_k")]
        if local[name] is not None and (docbank[name] is None or docbank[name] < local[name] - allowed):
            failures.append(name)
    if (docbank["leakage"] or docbank["below_floor"] or docbank["must_not_violations"] or docbank["errors"]
            or docbank["probe_failures"] > local["probe_failures"]):
        failures.append("leakage-or-floor")
    if docbank["p95_ms"] is None or docbank["p95_ms"] > tolerance["p95_budget_ms"]:
        failures.append("p95-budget")
    return failures
