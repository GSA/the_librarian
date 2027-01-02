"""Before/after eval: hybrid search over a synthetic corpus (Kata bdq2). Offline; no model, network or instance data.

``python -m tests.hybrid_search_eval`` builds the corpus in ``tests/hybrid_fixture.py`` (plus one document that is
written but not selected), embeds it with the concept-table embedder and runs every case twice: *before* is the
lexical search, *after* is hybrid. The report holds counts and rates only: hit@1, hit@5 and MRR per tag, absence
queries that return hits (false positives) or whose absence classification differs, and hits from the unselected
document (leakage). The embedder stands in for a real model; the numbers show the fusion and the boundaries, not a
model's quality."""
from contextlib import closing
import json
import sys

from tests.hybrid_fixture import ABSENT, CASES, DOCUMENTS, ConceptEmbedder, fake_config, write
from tests.support import WorkspaceCase
from tools.context_index import context_index as index
from tools.hybrid import store as vectors
from tools.hybrid.retriever import HybridRetriever
from tools.substrate import registry

K = 5
UNSELECTED = "# Outbound transfers draft\n\nThe platform exports records to the partner bureau and archive copies.\n"


class Fixture(WorkspaceCase):
    def runTest(self):  # a fixture only
        pass


def rates(ranks):
    found = [rank for rank in ranks if rank]
    total = len(ranks)
    return {"cases": total, "hit_at_1": round(sum(rank == 1 for rank in ranks) / total, 6),
            "hit_at_5": round(len(found) / total, 6), "mrr": round(sum(1 / rank for rank in found) / total, 6)}


def measure(retriever, mode):
    ranks, leaked, absent_hits, absence_changed = {}, 0, 0, 0
    for query, expected, tag in CASES:
        hits = retriever.search(query, limit=K, filters={"mode": mode}).hits
        paths = [hit.record["path"] for hit in hits]
        leaked += sum(path.endswith("draft.md") for path in paths)
        wanted = "documents/" + expected
        ranks.setdefault(tag, []).append(paths.index(wanted) + 1 if wanted in paths else None)
    for query in ABSENT:
        result = retriever.search(query, limit=K, filters={"mode": mode})
        absent_hits += len(result.hits)
        base = registry.retriever("local", connection=retriever.inner.connection, root=retriever.root)
        absence_changed += retriever.absence(query) != base.absence(query)
    return {**{tag: rates(values) for tag, values in sorted(ranks.items())}, "absence_queries": len(ABSENT),
            "absence_hits_total": absent_hits, "absence_classification_changed": absence_changed,
            "unselected_document_hits": leaked}


def report():
    fixture = Fixture()
    fixture.setUp()
    try:
        write(fixture, DOCUMENTS)
        (fixture.root / "documents" / "draft.md").write_text(UNSELECTED)  # on disk, not in the selection
        config, embedder = fake_config(), ConceptEmbedder()
        with closing(index.readonly(fixture.db)) as connection:
            counts = vectors.sync(connection, fixture.db, config, embedder)
            local = registry.retriever("local", connection=connection, root=fixture.root)
            retriever = HybridRetriever(local, config=config, provider=embedder, db=fixture.db, root=fixture.root)
            return {"documents": len(DOCUMENTS), "passages_embedded": counts["vectors_written"],
                    "embedding_calls": counts["embedding_calls"], "embedder": "concept table (synthetic)",
                    "before_lexical": measure(retriever, "lexical"), "after_hybrid": measure(retriever, "hybrid")}
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    json.dump(report(), sys.stdout, indent=2)
    print()
