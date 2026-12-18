"""Before/after eval for the docbank Retriever backend (Kata ghvn).

``python -m tests.docbank_retriever_eval`` builds one synthetic instance (documents with two sections each, one
document with an open claim correction, one unreviewed new version of a reviewed document, one pending
addition) and runs the same section queries and absent-topic queries through each backend over the same published
index: ``local`` and, when the registry has it and ``DOCBANK_BIN`` names a binary, ``docbank`` against a scratch
API-only daemon, fenced to the published snapshot. Per backend it reports:

* ``section_mrr_at_10`` and ``recall_at_5`` / ``recall_at_10``: whether the document holding the section a query
  names ranks in the top 5 / 10 (the local lane indexes line records, docbank indexes heading sections, so the
  comparison is by document); ``section_hit_at_1``: the top hit names the exact section (docbank heading anchors; the local lane cites
  line records, so it reports null);
* ``absence_accuracy``: absent-topic queries answered ``absent-corpus`` (and present ones never reported absent);
* ``below_floor``: hits from a low-confidence document under ``exclude`` (must be 0);
* ``leakage``: hits from the unreviewed or pending versions, which no search may return (must be 0);
* ``latency_p50_ms`` / ``latency_p95_ms``: per search.

On the PR base commit ``docbank`` is not a registered Retriever backend, so it reports ``available: false``
(before). Every document is synthetic text written here; no instance data is read."""
from contextlib import closing
import json
import re
import statistics
import sys
import time

from tools.review_events import corrections
from tools.substrate import registry

DOCUMENTS = 12
TOPICS = ("lattice", "quorum", "ferrite", "meridian", "tundra", "cobalt", "mosaic", "nimbus", "obelisk", "pylon",
          "quartz", "russet")


def corpus():
    """``{name: markdown}``: document ``i`` has an overview and a ``Details`` section, each with its own token."""
    documents = {}
    for number, topic in enumerate(TOPICS[:DOCUMENTS]):
        documents[f"doc{number:02d}.md"] = (
            f"# Notes {number:02d}\n\nOverview of {topic} handling. Shared planning vocabulary.\n\n"
            f"## Details\n\nProcedure for {topic}-{number:02d} detail. Shared planning vocabulary.\n")
    return documents


def queries():
    """``[(query, document name, anchor)]`` for section queries (the token lives in one section) and absent ones."""
    found = []
    for number, topic in enumerate(TOPICS[:DOCUMENTS]):
        found.append((f"{topic}-{number:02d} procedure", f"doc{number:02d}.md", f"notes-{number:02d}/details"))
        found.append((f"overview {topic}", f"doc{number:02d}.md", f"notes-{number:02d}"))
    return found


ABSENT = ("zzabsent1 zzabsent2", "unobtainium vibranium", "qqxxzz wwyyvv", "flogiston aether")
LEAK_TOKEN, PENDING_TOKEN, LOW_TOKEN = "unreviewedtoken", "pendingtoken", "disputedtoken"


def percentile(values, fraction):
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(fraction * len(ordered)))], 3) if ordered else None


def measure(backend, fixture, reader):
    paths = {name: fixture.paths[name] for name in fixture.versions}
    by_path = {path: name for name, path in paths.items()}
    ranks, exact, durations = [], 0, []
    for query, name, anchor in queries():
        begin = time.perf_counter()
        hits = reader.search(query, limit=10).hits
        durations.append((time.perf_counter() - begin) * 1000)
        docs = [hit.locator.partition("#")[0] for hit in hits]
        ranks.append(next((place for place, path in enumerate(docs, 1) if path == paths[name]), None))
        exact += bool(hits) and hits[0].locator.partition("#")[2].startswith(anchor)
    absent = sum(reader.absence(query)["classification"] == "absent-corpus" for query in ABSENT)
    present_ok = sum(reader.absence(query)["classification"] != "absent-corpus" for query, _, _ in queries()[:4])
    leaked = below = 0
    for token in (LEAK_TOKEN, PENDING_TOKEN):
        leaked += len(reader.search(token, limit=10).hits)
    disputed = reader.search(LOW_TOKEN, limit=10, filters={"confidence": "exclude"}).hits
    below += len(disputed)
    total = len(ranks)
    return {"available": True, "queries": total, "absent_queries": len(ABSENT),
            "section_mrr_at_10": round(sum(1 / r for r in ranks if r) / total, 4),
            "recall_at_5": round(sum(bool(r and r <= 5) for r in ranks) / total, 4),
            "recall_at_10": round(sum(bool(r) for r in ranks) / total, 4),
            "section_hit_at_1": round(exact / total, 4) if backend == "docbank" else None,
            "absence_accuracy": round((absent + present_ok) / (len(ABSENT) + 4), 4),
            "below_floor": below, "leakage": leaked,
            "latency_p50_ms": percentile(durations, 0.5), "latency_p95_ms": percentile(durations, 0.95)}


def build(daemon):
    from tests.docbank_retriever_fixture import Instance
    fixture = Instance()
    fixture.setUp()
    documents = corpus()
    documents["doc00.md"] = documents["doc00.md"].replace("Overview of lattice handling.",
                                                         f"Overview of lattice handling {LOW_TOKEN}.")
    fixture.start(daemon, documents)
    path = fixture.paths["doc00.md"]
    corrections.append(fixture.root, [{
        "kind": "dispute", "locator": path + "#line-3", "claim": f"Overview of lattice handling {LOW_TOKEN}",
        "summary": "Disputed.", "source": {"type": "question", "question": "Q?", "answer": "A.",
                                           "answered_by": "reviewer", "answered_on": "2024-05-01"}}],
        "eval-runner", "req-1", corrections.status(fixture.root)["state_token"])
    fixture.add("doc01.md", corpus()["doc01.md"] + f"\nNew {LEAK_TOKEN} text.\n", previous="doc01.md", select=False)
    fixture.add("late.md", f"# Late\n\nPending {PENDING_TOKEN} addition.\n")
    return fixture


def report():
    from tests import docbank_daemon
    result = {}
    daemon = docbank_daemon.Daemon(extra_config=docbank_daemon.RENDITION_CONFIG) if docbank_daemon.binary() else None
    try:
        if daemon is None:
            fixture = None
        else:
            fixture = build(daemon)
        if fixture is None:
            result["local"] = result["docbank"] = {"available": False, "reason": docbank_daemon.SKIP}
            return result
        from tools.context_index import context_index as index
        connection = index.readonly(fixture.db)
        fixture.addCleanup(connection.close)
        local = registry.retriever("local", connection=connection, root=fixture.root)
        result["local"] = measure("local", fixture, _Local(local, fixture))
        if "docbank" not in registry.BACKENDS["retriever"]:
            result["docbank"] = {"available": False, "reason": "no docbank retriever is registered"}
        else:
            result["docbank"] = measure("docbank", fixture, fixture.retriever())
        return result
    finally:
        if daemon is not None:
            daemon.stop()
        if "fixture" in locals() and fixture is not None:
            fixture.doCleanups()


class _Local:
    """The local backend over the same published index; the pending and unreviewed documents are not in it."""

    def __init__(self, retriever, fixture):
        self.retriever = retriever

    def search(self, query, *, limit, filters=None):
        return self.retriever.search(query, limit=limit, filters=filters)

    def absence(self, query, *, filters=None):
        return self.retriever.absence(query, filters=filters)


if __name__ == "__main__":
    json.dump(report(), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
