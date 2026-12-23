"""Before/after eval for the measured retrieval comparison and passage scoring (Kata batn).

``python -m tests.retrieval_compare_eval`` builds one synthetic instance (the parity eval's twelve two-section
documents, an open claim correction, plus four documents whose passages are scored) bound to a scratch API-only
docbank daemon and runs ``tools.substrate.retrieval_compare`` over it, then repeats the run with one injected
behavior per scenario. The scratch daemon has no embedding binding, so a verified hybrid answer is *simulated*:
the scripted scenarios rewrite what the daemon reports about a lexical search (its actual mode, degradations,
coverage). The wrapper changes the report, not the ranking, which is the point: the same ranking numbers must not
pass when the mode was not what was asked for.

Before (the PR base commit): the parity gate's ``retrieval`` check scored only a lexical request. It had no hybrid
tier, so a hybrid comparison was either absent or, scored by numbers, indistinguishable from a lexical answer; a
refused absence was an error or a wrong answer; every locator was reduced to its document, so a right document
with the wrong section was a hit; and no claim was ever read. After: each scenario reports its actual mode and
status. Every document is synthetic text written here; no instance data is read."""
import json
import sys

from tests import docbank_daemon, docbank_retriever_eval as base, parity_eval
from tools.substrate import parity, retrieval_compare

PASSAGE_DOCUMENTS = {
    "alpha.md": "# Alpha\n\nIntro quartzite sentinel.\n\n## Limits\n\nThe ceiling is nine units.\n",
    "beta.md": "# Beta\n\nIntro basaltic harbor.\n\n## Limits\n\nThe allowance is seven crates.\n",
    "gamma.md": "# Gamma\n\nThe allowance is seven crates, said the summary.\n",
    "delta.md": "# Delta\n\nIntro obsidian lantern.\n\n## Limits\n\nThe ledger is closed on Fridays.\n",
}
SHA = "0" * 64


class Script:
    """A fresh docbank retriever whose hybrid ``/api/v1/search`` and coverage reports a scenario rewrites; lexical
    requests pass through untouched."""

    def __init__(self, fixture, *, search=None, coverage=None):
        self.inner, self.search_report, self.coverage_report = fixture.retriever(), search, coverage
        self.original = self.inner._call
        self.inner._call = self.call

    def call(self, method, path, **options):
        sent = options.get("body") or {}
        if self.search_report and path == "/api/v1/search" and sent.get("mode") == "hybrid":
            options = {**options, "body": {**sent, "mode": "lexical"}}  # the scratch daemon cannot embed: simulate
        response = self.original(method, path, **options)
        rewrite = (self.search_report if path == "/api/v1/search" and sent.get("mode") == "hybrid" and self.search_report
                   else self.coverage_report if path == "/api/v1/coverage" else None)
        if rewrite:
            body = json.loads(response.body)
            rewrite(body, sent)
            response.body = json.dumps(body).encode()
        return response

    def __getattr__(self, name):
        return getattr(self.inner, name)


def complete(report, request):
    n = len(request.get("fence", {}).get("content_version_ids", ()))
    report["actual_mode"], report["degradations"] = "hybrid", []
    report["coverage"] = {"binding_required": True, "scoped_documents": n, "complete_documents": n, "state": "complete"}


def fallback(report, request):
    report["degradations"] = ["semantic_unavailable"]  # asked for hybrid, answered by keyword search


def incomplete(report, request):
    complete(report, request)
    report["coverage"]["complete_documents"] = max(0, report["coverage"]["scoped_documents"] - 1)
    report["coverage"]["state"] = "incomplete"


def mixed(report, request):  # the normal tier answered hybrid, the low-confidence tier fell back
    if len(request.get("fence", {}).get("content_version_ids", ())) <= 2:
        fallback(report, request)
    else:
        complete(report, request)


def thin(report, request):
    for item in report["results"]:
        item.pop("lexical_score", None)


def refuse_absence(body, request):
    body["renditions"]["complete"] = 0


def passages(fixture, ctx):
    """The passage cases of the synthetic documents. The local backend names a section by its own line anchor, so
    the local locator of each section is the one the local lexical lane returns for a query that finds only it."""
    def locator(retriever, query):
        return retriever.search(query, limit=1).hits[0].locator
    path = fixture.paths
    local = {"limits": locator(ctx.local, "ceiling nine"), "intro": locator(ctx.local, "quartzite sentinel")}
    docbank = {"limits": path["alpha.md"] + "#alpha/limits", "intro": path["alpha.md"] + "#alpha"}
    return [
        {"id": "right-section", "paths": [path["alpha.md"]], "claim": "The ceiling is nine units",
         "query": "ceiling nine", "locators": {"local": local["limits"], "docbank": docbank["limits"]}},
        {"id": "right-document-wrong-section-search", "paths": [path["alpha.md"]],
         "claim": "The ceiling is nine units", "query": "quartzite sentinel"},
        {"id": "right-document-wrong-section-citation", "paths": [path["alpha.md"]],
         "claim": "The ceiling is nine units",
         "locators": {"local": local["intro"], "docbank": docbank["intro"]}, "expect": "wrong-section"},
        {"id": "equivalent-passages", "paths": [path["beta.md"], path["gamma.md"]],
         "claim": "The allowance is seven crates", "query": "allowance crates"},
        {"id": "stale-citation", "paths": [path["alpha.md"]], "claim": "The ceiling is nine units",
         "locators": {"local": local["limits"], "docbank": docbank["limits"]}, "expected_content_sha256": SHA,
         "expect": "stale"},
        {"id": "missing-citation", "paths": [path["delta.md"]], "claim": "The warehouse opens at dawn",
         "locators": {"local": path["delta.md"] + "#gone", "docbank": path["delta.md"] + "#gone"},
         "expect": "missing"},
    ]


def summary(report):
    tiers = {}
    for name, tier in report["tiers"].items():
        tiers[name] = {"status": tier["status"], "failures": tier["failures"], "requests": tier["requests"],
                       "metrics_within_tolerance": tier["metrics_within_tolerance"],
                       "scored": tier["scored_cases"], "known": tier["known_item_cases"],
                       "absence": {k: tier["absence"][k] for k in ("correct", "incorrect", "refused", "error")},
                       "errors": tier["errors"], "leakage": tier["leakage"], "hit_at_10": tier["hit_at_10"],
                       "recall_at_10": tier["recall_at_10"], "mrr": tier["mrr"],
                       "keyword_samples": tier["keyword_budget"]["samples"],
                       "keyword_within": tier["keyword_budget"]["within"],
                       "keyword_enforced": tier["keyword_budget_enforced"]}
    cited = report["passages"]
    return {"status": report["status"], "denominators": report["denominators"], "tiers": tiers,
            "passages": {"evaluated": cited["evaluated"], "status": cited["status"],
                         "search": {n: {"status": s["status"], "observed": s["observed"],
                                        "hit_at_k": s["hit_at_k"], "document_hit_at_k": s["document_hit_at_k"]}
                                    for n, s in cited["search"].items()},
                         "citation": {n: {"status": s["status"], "observed": s["observed"]}
                                      for n, s in cited["citation"].items()}}}


def scenarios(fixture, ctx, corpus, claims):
    def with_(**changes):
        values = dict(root=ctx.root, connection=ctx.connection, state=ctx.state, db=ctx.db, local=ctx.local,
                      docbank=ctx.docbank, store=ctx.store, extractors=ctx.extractors)
        return parity.Context(**{**values, **changes})
    last = [{**case, "low_confidence": "last"} for case in corpus]
    return {
        "lexical-only": (with_(), corpus, claims, False),
        "keyword-budget-reported-only": (with_(), corpus, claims, False, {"keyword_ms": 0.0001}),
        "keyword-budget-enforced": (with_(), corpus, claims, False, {"keyword_ms": 0.0001, "enforce_keyword": True}),
        "hybrid-refused-by-daemon": (with_(), corpus, claims, True),
        "hybrid-verified": (with_(docbank=Script(fixture, search=complete)), corpus, claims, True),
        "hybrid-fell-back-to-keyword": (with_(docbank=Script(fixture, search=fallback)), corpus, claims, True),
        "hybrid-mixed-tiers": (with_(docbank=Script(fixture, search=mixed)), last, claims, True),
        "hybrid-incomplete-coverage": (with_(docbank=Script(fixture, search=incomplete)), corpus, claims, True),
        "absence-coverage-refused": (with_(docbank=Script(fixture, coverage=refuse_absence)), corpus, claims, False),
        "no-passages": (with_(), corpus, [], False),
    }


def report():
    if docbank_daemon.binary() is None:
        return {"after": {"available": False, "reason": docbank_daemon.SKIP},
                "before": {"gate": "document-level lexical only; no hybrid tier, no passage scoring"}}
    daemon = docbank_daemon.Daemon(extra_config=docbank_daemon.RENDITION_CONFIG)
    fixture = base.build(daemon)
    try:
        for name, text in PASSAGE_DOCUMENTS.items():
            fixture.add(name, text)
        fixture.reindex()
        ctx = parity_eval.context(fixture, daemon)
        corpus, claims = parity_eval.cases(fixture), passages(fixture, ctx)
        result = {name: summary(retrieval_compare.run(run[0], run[1], passages=run[2], hybrid=run[3], passes=2,
                                                      **(run[4] if len(run) > 4 else {})))
                  for name, run in scenarios(fixture, ctx, corpus, claims).items()}
        return {"before": {"gate": "document-level lexical only; no hybrid tier, no passage scoring"},
                "after": result}
    finally:
        daemon.stop()
        fixture.doCleanups()


if __name__ == "__main__":
    json.dump(report(), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
