"""Before/after eval: one hit per document in the top results (Kata qbft).

``python -m tests.one_hit_per_document_eval`` builds a synthetic corpus (every text is written here; no instance
data is read) in which three topics each have one to three verbose documents whose sections repeat the query terms and
a few documents that mention them once. Each topic's query is searched for the documents that mention them once.
*Before* is the section-level result (every section ranked on its own); *after* is the one-per-document result
the ``search`` command returns. The report holds rates and counts only: hit@10, MRR of the first expected
document, and how many documents appear more than once in a top ten."""
from collections import Counter
from contextlib import closing
import json
import sys

from tests.support import WorkspaceCase
from tools.context_index import context_index as index
from tools.substrate import registry
from tools.substrate.one_per_document import OnePerDocument

TOPICS = ("gateway failover", "ledger rotation", "pump calibration")
CROWD = (3, 2, 1)  # verbose documents per topic: how crowded each topic's section-level top ten is
SECTIONS, TARGETS, K = 4, 3, 10


def corpus():
    """``{file name: text}`` and the cases ``(query, expected file name)``."""
    documents, cases = {}, []
    for number, topic in enumerate(TOPICS):
        for item in range(CROWD[number]):
            body = "".join(f"## Part {part}\n\n{topic} {topic} procedure {part} {topic} details.\n\n"
                           for part in range(SECTIONS))
            documents[f"verbose-{number}-{item}.md"] = f"# Procedure {number}-{item}\n\n{topic} {topic} overview.\n\n{body}"
        for item in range(TARGETS):
            filler = " ".join(f"background{number}{item}{word}" for word in range(60))
            name = f"target-{number}-{item}.md"
            documents[name] = f"# Case study {number}-{item}\n\n{filler} the {topic} came up once {filler}\n"
            cases.append((topic, name))
    return documents, cases


class Fixture(WorkspaceCase):
    def runTest(self):  # a fixture only
        pass


def measure(connection, root, cases, *, grouped):
    ranks, repeated = [], 0
    retriever = registry.retriever("local", connection=connection, root=root)
    retriever = OnePerDocument(retriever) if grouped else retriever
    for query, expected in cases:
        paths = [hit.record["path"] for hit in retriever.search(query, limit=K).hits]
        wanted = "documents/" + expected
        ranks.append(paths.index(wanted) + 1 if wanted in paths else None)
        repeated += sum(count > 1 for count in Counter(paths).values())
    found = [rank for rank in ranks if rank]
    return {"cases": len(ranks), "hit_at_10": round(len(found) / len(ranks), 6),
            "mrr": round(sum(1 / rank for rank in found) / len(ranks), 6), "documents_repeated": repeated}


def report():
    documents, cases = corpus()
    fixture = Fixture()
    fixture.setUp()
    try:
        (fixture.root / "documents").mkdir()
        for name, text in documents.items():
            (fixture.root / "documents" / name).write_text(text)
        fixture.config["documents"] = [{"path": f"documents/{name}", "role": "toolkit-documentation",
                                        "context": []} for name in documents]
        fixture.build()
        with closing(index.readonly(fixture.db)) as connection:
            return {"documents": len(documents),
                    "before": measure(connection, fixture.root, cases, grouped=False),
                    "after": measure(connection, fixture.root, cases, grouped=True)}
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    json.dump(report(), sys.stdout, indent=2)
    print()
