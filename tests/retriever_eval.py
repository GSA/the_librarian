"""Before/after retrieval eval for the Retriever port (Kata qmpw): a synthetic corpus, a fixed case set and
the evals scorecard, reduced to body-free facts.

``python -m tests.retriever_eval`` prints the report. It uses only the public ``index.search`` entry point
and ``tools.evals``, so it runs unchanged on the commit before the port and on the one after; the committed
golden (``tests/retriever_eval_golden.json``) was produced before the port and must stay identical.
The corpus is synthetic text written here; no instance data is read or stored.
"""
from contextlib import closing
import hashlib
import json
import re
import sys

from tests.support import WorkspaceCase
from tools.context_index import context_index as index
from tools.evals import cases as case_file
from tools.evals import runner
from tools.review_events import corrections
from tools.review_events import event_store as events

DOCUMENTS = {
    "orbit.md": "# Orbital Mechanics\n\nKepler ellipse periapsis apoapsis notes.\n\n"
                "## Transfer Windows\n\nHohmann transfer burn timing and rotation schedule.\n",
    "garden.md": "# Garden Planning\n\nTomato trellis compost rotation.\n\n"
                 "## Irrigation\n\nDrip emitter spacing schedule.\n",
    "kitchen.md": "# Kitchen Inventory\n\nSaffron cardamom pantry rotation.\n",
    "policy.md": "# Retention Policy\n\nBackups are kept for 30 days before deletion.\n"
                 "Logs are reviewed weekly by the operations team.\n\n## Exceptions\n\nLegal holds suspend deletion.\n",
    "shared.md": "# Shared Rotation\n\nRotation rotation rotation overview.\n",
}
CLAIM = "Backups are kept for 30 days"
SOURCE = {"type": "question", "question": "How long are backups kept?", "answer": "Thirty days.",
          "answered_by": "records-officer", "answered_on": "2024-05-01"}
# (id, query, limit, path, low_confidence)
SEARCHES = (
    ("known-single", "saffron", 5, None, "include"),
    ("known-many", "rotation", 10, None, "include"),
    ("two-terms", "transfer burn", 5, None, "include"),
    ("limit-one", "rotation", 1, None, "include"),
    ("path-scoped", "rotation", 10, "documents/garden.md", "include"),
    ("nested-section", "hohmann", 5, None, "include"),
    ("corrected-include", "backups", 5, None, "include"),
    ("corrected-last", "deletion", 5, None, "last"),
    ("corrected-exclude", "deletion", 5, None, "exclude"),
    ("all-excluded", "backups", 5, "documents/policy.md", "exclude"),
    ("absent-corpus", "zzqqxx wwvvuu", 5, None, "include"),
    ("absent-partial", "saffron zzqqxx", 5, None, "include"),
    ("present-uncombined", "saffron kepler", 5, None, "include"),
    ("absent-in-path", "saffron", 5, "documents/orbit.md", "include"),
)


class Corpus(WorkspaceCase):
    def runTest(self):  # a WorkspaceCase is only a fixture here
        pass

    def setUp(self):
        super().setUp()
        (self.root / "documents").mkdir()
        for name, text in DOCUMENTS.items():
            (self.root / "documents" / name).write_text(text)
        self.config["documents"] = [{"path": f"documents/{name}", "role": "policy" if name == "policy.md"
                                     else "toolkit-documentation", "context": []} for name in DOCUMENTS]
        self.registration()
        events.initialize(self.root)
        corrections.initialize(self.root)
        self.build()
        state = corrections.status(self.root)["state_token"]
        corrections.append(self.root, [{
            "kind": "dispute", "locator": "documents/policy.md#retention-policy", "claim": CLAIM,
            "summary": "The records schedule says 90 days.",
            "source": {"type": "document", "receipt_id": "D1", "locator": "sources/README.txt#retention"}}],
            "eval-runner", "req-1", state)


def report():
    """A body-free report: per-search envelope hash, ranked locators, confidence and absence facts, plus
    the evals scorecard aggregates for the same queries."""
    fixture = Corpus()
    fixture.setUp()
    try:
        searches = {}
        with closing(index.readonly(fixture.db)) as connection:
            for name, query, limit, path, mode in SEARCHES:
                result = index.search(connection, query, limit, path, root=fixture.root, low_confidence=mode)
                encoded = re.sub(r"cor-[0-9a-f]{20}", "cor-ID",  # ids are minted from the clock
                                 json.dumps(result, sort_keys=True, ensure_ascii=False))
                searches[name] = {
                    "envelope_sha256": hashlib.sha256(encoded.encode()).hexdigest(),
                    "locators": [hit["locator"] for hit in result["hits"]],
                    "levels": [hit["confidence"]["level"] for hit in result["hits"]],
                    "absence": (result.get("absence") or {}).get("classification"),
                    "filtered": (result.get("filtered") or {}).get("classification"),
                    "excluded": result.get("low_confidence_excluded"),
                }
        cases = [{"id": name, "origin": "authored", "query": query, "k": limit,
                  **({"path": path} if path else {}), "low_confidence": mode,
                  **({"expect_absent": True} if searches[name]["absence"] or searches[name]["filtered"]
                     else {"expect_paths": sorted({locator.partition("#")[0]
                                                   for locator in searches[name]["locators"]})})}
                 for name, query, limit, path, mode in SEARCHES]
        document = {"schema": case_file.SCHEMA, "cases": cases}
        card = runner.run(fixture.root, document, "0" * 64)
        return {"searches": searches, "scorecard": {
            "aggregates": card["aggregates"],
            "cases": [{key: value for key, value in outcome.items() if key != "duration_ms"}
                      for outcome in card["cases"]]}}
    finally:
        fixture.doCleanups()


def main():
    json.dump(report(), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
