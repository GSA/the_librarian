"""Before/after eval: newest edition first across a multi-edition family (Kata cmdj).

``python -m tests.recency_eval`` builds one synthetic family of four editions with identical text (so relevance ties
exactly): v1 (D1), v2 (D2), v3 (D3) and a late-ingested archive copy of v1 (D4, the highest receipt number). Declared
validity windows say when each was in force. Each case asks which edition a search ranks first on a date (``as_of``
``None`` is today). *Before* is the previous order (relevance, then receipt number); *after* is ``recency.rank``.
The report holds counts only: hit@1 over all cases, and ``historical_regressions``, the as_of cases that *before*
answered correctly and *after* does not."""
import json
import sys
from unittest.mock import patch

from tools.context_index import recency
from tests.test_validity import ValidityCase

# (as_of, receipts that are an acceptable first hit: the edition in force on that date)
CASES = ((None, {"D3"}), ("2026-06-01", {"D3"}), ("2025-05-01", {"D2"}), ("2025-02-01", {"D1", "D4"}),
         ("2024-06-01", {"D1", "D4"}), ("2024-01-15", {"D1", "D4"}))


class Family(ValidityCase):
    def runTest(self):  # a fixture only
        pass

    def build_family(self):
        self.register("D4", "S4", "A-input-4")
        self.archive = self.edition("D4")
        day = "2025-02-28"
        self.declare("req-eval-1", receipt="D1", effective_from="2024-01-15", effective_to=day, superseded_by=["D2"])
        self.declare("req-eval-2", receipt="D4", effective_from="2024-01-15", effective_to=day, superseded_by=["D2"])
        self.declare("req-eval-3", receipt="D2", effective_from="2025-03-01", effective_to="2025-09-09",
                     superseded_by=["D3"])
        self.declare("req-eval-4", receipt="D3", effective_from="2025-09-10")
        self.receipts = {self.old: "D1", self.new: "D2", self.newest: "D3", self.archive: "D4"}

    def first(self, as_of):
        return self.receipts[self.search(as_of)["hits"][0]["path"]]


def before(candidates, as_of=None):
    return [c.item for c in sorted(candidates, key=lambda c: (-c.relevance, -c.receipt))]


def measure(fixture, rank):
    with patch.object(recency, "rank", rank):
        return [fixture.first(as_of) in wanted for as_of, wanted in CASES]


def report():
    fixture = Family()
    fixture.setUp()
    try:
        fixture.build_family()
        legacy, current = measure(fixture, before), measure(fixture, recency.rank)
        return {"cases": len(CASES), "before": {"hit_at_1": round(sum(legacy) / len(CASES), 6)},
                "after": {"hit_at_1": round(sum(current) / len(CASES), 6)},
                "historical_regressions": sum(a and not b for (as_of, _), a, b in zip(CASES, legacy, current)
                                              if as_of is not None)}
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    json.dump(report(), sys.stdout, indent=2)
    print()
