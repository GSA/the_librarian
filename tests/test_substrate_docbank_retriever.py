"""The ``docbank`` Retriever backend (Kata ghvn): the shared contract against a scratch daemon, then the fence.

Skipped with a reason when no docbank binary (a build with section search and 65,536-version fences) is available.
Every document is synthetic."""
import sqlite3
from contextlib import closing
import unittest

from tests import docbank_daemon
from tests.docbank_retriever_fixture import Instance
from tests.substrate_contract import RetrieverContract
from tools.review_events import corrections
from tools.substrate import registry
from tools.substrate.ports import Retriever

DOCUMENTS = {
    "orbit.md": "# Orbital Mechanics\n\nKepler ellipse periapsis. Rotation schedule notes.\n\n"
                "## Transfer Windows\n\nHohmann transfer burn timing.\n",
    "garden.md": "# Garden Planning\n\nTomato trellis. Rotation rotation compost.\n\n"
                 "## Irrigation\n\nDrip emitter spacing. Rotation schedule. Backups pump.\n",
    "kitchen.md": "# Kitchen Inventory\n\nSaffron cardamom pantry rotation.\n",
    "policy.md": "# Retention Policy\n\nBackups backups backups are kept for 30 days.\n\n"
                 "## Exceptions\n\nLegal holds suspend deletion.\n",
}
CLAIM = "Backups backups backups are kept for 30 days"
RECEIPT = "data/extractions/.local/D9/" + "a" * 64 + "/extraction.json"


@unittest.skipUnless(docbank_daemon.binary(), docbank_daemon.SKIP)
class DaemonCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.daemon = docbank_daemon.Daemon(extra_config=docbank_daemon.RENDITION_CONFIG)
        cls.addClassCleanup(cls.daemon.stop)

    def instance(self, documents=DOCUMENTS, *, correct=True):
        """A published instance with a claim correction on ``policy.md`` and one superseded receipt."""
        fixture = Instance()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.start(self.daemon, documents)
        self.fixture = fixture
        if correct and "policy.md" in documents:
            corrections.append(fixture.root, [{
                "kind": "dispute", "locator": fixture.paths["policy.md"] + "#line-3", "claim": CLAIM,
                "summary": "Disputed.", "source": {"type": "question", "question": "How long?", "answer": "Ninety days.",
                                                   "answered_by": "records-officer", "answered_on": "2024-05-01"}}],
                "test-runner", "req-1", corrections.status(fixture.root)["state_token"])
        with closing(sqlite3.connect(fixture.db)) as db:
            db.execute("INSERT INTO superseded_receipts VALUES ('D9','D10',?,'2024-05-01')",
                       (fixture.paths["orbit.md"],))
            db.commit()
        return fixture

    def path(self, name):
        return self.fixture.paths[name]


class DocbankRetrieverContract(RetrieverContract, DaemonCase):
    def make_backend(self):
        self.instance()
        return self.fixture.retriever()

    def score_direction(self, lane):
        return "higher"  # docbank's lexical_score is BM25 where higher ranks better

    def scenario(self):
        orbit, garden, policy = self.path("orbit.md"), self.path("garden.md"), self.path("policy.md")
        return {
            "common_query": "rotation", "path": garden, "low_query": "backups", "low_path": policy,
            "absent_query": "zzqqxx wwvvuu", "partial_query": "saffron zzqqxx", "uncombined_query": "saffron kepler",
            "locator": orbit + "#orbital-mechanics", "other_locator": garden + "#garden-planning/irrigation",
            "superseded": (RECEIPT + "#orbital-mechanics", orbit),
            "missing_locator": orbit + "#no-such-section",
            "claim": (policy + "#renamed-section", "Legal holds suspend deletion",
                      policy + "#retention-policy/exceptions"),
        }

    def test_the_backend_satisfies_the_port_and_has_a_lexical_and_a_hybrid_lane(self):
        self.assertIsInstance(self.backend, Retriever)
        self.assertEqual((self.backend.name, self.backend.lanes), ("docbank", frozenset({"lexical", "hybrid"})))
