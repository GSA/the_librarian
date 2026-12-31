"""The ``docbank`` Retriever backend (Kata ghvn): the shared contract against a scratch daemon, then the fence.

Skipped with a reason when no docbank binary (a build with section search and 65,536-version fences) is available.
Every document is synthetic."""
import json
import sqlite3
from contextlib import closing
import unittest
from unittest import mock

from tests import docbank_daemon
from tests.docbank_retriever_fixture import Instance
from tests.substrate_contract import RetrieverContract
from tools import signed_json
from tools.review_events import corrections
from tools.substrate import docbank_snapshot
from tools.substrate.errors import RetrieverFailure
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


class FenceTests(DaemonCase):
    """The snapshot, the pinned versions and the refusals that keep every search inside the fence."""

    def setUp(self):
        self.fixture = self.instance({"orbit.md": "# Orbit\n\nKepler ellipse. Shared rotation notes.\n",
                                      "garden.md": "# Garden\n\nTomato trellis. Shared rotation notes.\n"}, correct=False)

    def docs(self, found):
        return {hit.locator.partition("#")[0] for hit in found.hits}

    def test_a_word_matches_only_itself_in_search_and_absence(self):
        self.fixture.add("trellis.md", "# Trellises\n\nTrellised trellises.\n")
        self.fixture.reindex()
        reader = self.fixture.retriever()
        self.assertEqual(self.docs(reader.search("trellis", limit=5)), {self.path("garden.md")})
        self.assertEqual(reader.absence("trell")["classification"], "absent-corpus")

    def test_a_new_unreviewed_version_never_appears_and_the_reviewed_one_is_still_served(self):
        self.fixture.add("orbit.md", "# Orbit\n\nUnreviewed uniqueword arrives. Shared rotation notes.\n",
                         previous="orbit.md", select=False)
        reader = self.fixture.retriever()
        self.assertEqual(reader.search("uniqueword", limit=5).hits, ())
        self.assertIn(self.path("orbit.md"), self.docs(reader.search("kepler", limit=5)))
        self.assertEqual(reader.get(self.path("orbit.md") + "#orbit")["pieces"][0]["text"].count("Kepler"), 1)

    def test_additions_are_pending_until_publication_then_served(self):
        self.fixture.add("lab.md", "# Lab\n\nFermentation uniqueword notes.\n")
        reader = self.fixture.retriever()
        found = reader.search("uniqueword", limit=5)
        self.assertEqual((found.hits, found.details["pending_documents"]), ((), 1))
        self.assertTrue(reader.search("kepler", limit=5).hits)  # a new document never makes search refuse
        self.fixture.reindex()
        again = self.fixture.retriever()
        self.assertEqual(len(again.search("uniqueword", limit=5).hits), 1)
        self.assertEqual(again.search("kepler", limit=5).details["pending_documents"], 0)

    def test_a_replaced_edition_is_not_served_as_current_and_the_replacement_waits_for_publication(self):
        old = self.path("orbit.md")
        self.fixture.revise("orbit.md", "# Orbit\n\nRevised uniqueword edition.\n")
        reader = self.fixture.retriever()
        self.assertNotIn(old, self.docs(reader.search("kepler", limit=5)))
        self.assertEqual(reader.get(old + "#orbit")["status"], "stale")
        self.assertEqual(reader.search("uniqueword", limit=5).hits, ())
        self.fixture.reindex()
        after = self.fixture.retriever()
        self.assertEqual(self.docs(after.search("uniqueword", limit=5)), {self.path("orbit.md")})
        self.assertEqual(after.search("kepler", limit=5).hits, ())

    def test_every_hit_is_inside_the_fence_and_an_empty_scope_issues_no_query(self):
        reader = self.fixture.retriever()
        calls = []
        original = reader._call
        reader._call = lambda method, path, **kw: (calls.append(path), original(method, path, **kw))[1]
        wanted = self.fixture.versions["orbit.md"]
        found = reader.search("rotation", limit=10, filters={"path": self.path("orbit.md")})
        self.assertEqual({hit.record["docbank"]["content_version_id"] for hit in found.hits}, {wanted.version_id})
        calls.clear()
        empty = reader.search("rotation", limit=10, filters={"versions": ["0" * 64]})
        self.assertEqual((empty.hits, calls), ((), []))

    def test_a_search_over_a_replaced_vault_is_refused(self):
        reader = self.fixture.retriever()
        reader.record = {**reader.record, "vault_uid": "11111111-1111-4111-8111-111111111111"}
        with self.assertRaises(RetrieverFailure) as raised:
            reader.search("rotation", limit=5)
        self.assertEqual(raised.exception.code, "vault-mismatch")


def padded(reader, count):
    """``reader`` whose snapshot names ``count`` versions: its real ones and synthetic IDs docbank does not hold
    (a search fence leaves unknown versions out, so only the request size changes)."""
    import uuid
    documents = list(reader.record["documents"])
    for number in range(count - len(documents)):
        documents.append({**documents[0], "path": f"pad/{number}", "node_id": 10 ** 6 + number,
                          "version_id": str(uuid.uuid4()), "document_hash": f"{number:064x}"})
    reader.record = {**reader.record, "documents": documents}
    reader.by_path = {d["path"]: d for d in documents}
    reader.documents = {d["version_id"]: d for d in documents}
    return reader


class CapacityTests(DaemonCase):
    def setUp(self):
        self.fixture = self.instance({"orbit.md": "# Orbit\n\nKepler ellipse rotation.\n",
                                      "garden.md": "# Garden\n\nTomato trellis rotation.\n"}, correct=False)

    def sent(self, reader):
        sizes = []
        original = reader._call

        def call(method, path, **kw):
            if path == "/api/v1/search":
                sizes.append(len(kw["body"]["fence"]["content_version_ids"]))
            return original(method, path, **kw)
        reader._call = call
        return sizes

    def test_one_request_carries_the_whole_floor_at_4097_and_at_the_supported_maximum(self):
        for count in (4097, 65536):
            with self.subTest(versions=count):
                reader = padded(self.fixture.retriever(), count)
                sizes = self.sent(reader)
                found = reader.search("rotation", limit=10)
                self.assertEqual(sizes, [count])
                self.assertEqual(self.docs_of(found), {self.path("orbit.md"), self.path("garden.md")})

    def docs_of(self, found):
        return {hit.locator.partition("#")[0] for hit in found.hits}

    def test_one_above_the_maximum_is_an_explicit_capacity_error_and_sends_nothing(self):
        reader = padded(self.fixture.retriever(), 65537)
        sizes = self.sent(reader)
        with self.assertRaises(RetrieverFailure) as raised:
            reader.search("rotation", limit=10)
        self.assertEqual((raised.exception.code, sizes), ("fence-capacity", []))
        with self.assertRaises(RetrieverFailure):
            reader.absence("rotation")


class SnapshotTests(DaemonCase):
    def setUp(self):
        self.fixture = self.instance({"orbit.md": "# Orbit\n\nKepler ellipse rotation.\n",
                                      "garden.md": "# Garden\n\nTomato trellis rotation.\n"}, correct=False)

    def test_publication_binds_vault_generation_and_one_version_per_node(self):
        record = docbank_snapshot.load(self.fixture.db)
        self.assertEqual(record["vault_uid"], self.fixture.client.call("GET", "/api/v1/vault").json()["vault_id"])
        nodes = [d["node_id"] for d in record["documents"]]
        self.assertEqual((len(nodes), len(set(nodes))), (2, 2))

    def test_a_selected_rendition_without_a_binding_refuses_publication_and_keeps_the_last_snapshot(self):
        before = docbank_snapshot.load(self.fixture.db)
        self.fixture.add("lab.md", "# Lab\n\nFermentation notes.\n", bind=False)
        with self.assertRaises(RetrieverFailure) as raised:
            self.fixture.reindex()
        self.assertEqual(raised.exception.code, "snapshot-refused")
        self.assertEqual(docbank_snapshot.load(self.fixture.db), before)

    def test_ambiguous_bindings_are_refused(self):
        record = docbank_snapshot.load(self.fixture.db)
        first, second = record["documents"]
        for change in ({"node_id": first["node_id"]}, {"path": first["path"]}, {"version_id": first["version_id"]}, {"version_id": "nope"}):
            with self.subTest(change=change), self.assertRaises(RetrieverFailure):
                docbank_snapshot.check([first, {**second, **change}])

    def test_two_receipts_on_one_node_fence_the_later_and_report_the_earlier_uncovered(self):
        old, new = self.path("orbit.md"), None
        self.fixture.add("orbit.md", "# Orbit\n\nKepler ellipse rotation. Newer edition.\n", previous="orbit.md")
        self.fixture.retired.clear()  # both editions stay selected: two receipts, one docbank node
        record = self.fixture.reindex()
        fenced = {d["path"]: d for d in record["documents"]}
        new = next(path for path in fenced if path != self.path("garden.md") and path != old)
        self.assertEqual(sorted(fenced), sorted([self.path("garden.md"), new]))
        self.assertEqual(record["uncovered"], [old])
        found = self.fixture.retriever().search("rotation", limit=10)
        self.assertEqual((found.details["uncovered_documents"], found.details["uncovered_paths"]), (1, [old]))
        self.assertNotIn(old, {hit.locator.partition("#")[0] for hit in found.hits})

    def test_a_bad_binding_is_refused_even_when_a_later_receipt_holds_its_node(self):
        first, second = docbank_snapshot.load(self.fixture.db)["documents"]
        early = {**first, "receipt_id": "D1", "path": "early.md", "version_id": "nope"}
        late = {**first, "receipt_id": "D9"}
        with self.assertRaises(RetrieverFailure):
            docbank_snapshot._one_per_node([early, late, second])
        with self.assertRaises(RetrieverFailure):  # one version bound twice is not a node collision
            docbank_snapshot._one_per_node([{**first, "path": "other.md"}, first, second])

    def test_a_snapshot_written_with_floors_still_loads(self):
        path = docbank_snapshot.location(self.fixture.db)
        record = docbank_snapshot.load(self.fixture.db)
        signed_json.write(path, {**record, "floors": {"include": [], "exclude": []}})
        self.assertEqual(docbank_snapshot.load(self.fixture.db)["documents"], record["documents"])

    def test_a_missing_or_altered_snapshot_refuses_search_instead_of_searching_unfenced(self):
        path = docbank_snapshot.location(self.fixture.db)
        path.write_bytes(path.read_bytes().replace(b"vault_uid", b"vault_uiD"))
        with self.assertRaises(RetrieverFailure) as raised:
            self.fixture.retriever()
        self.assertEqual(raised.exception.code, "no-snapshot")

    def test_a_snapshot_from_another_publication_is_not_served(self):
        other = self.fixture.retriever().record
        self.fixture.add("lab.md", "# Lab\n\nFermentation notes.\n")
        self.fixture.build()  # a new index generation without a new snapshot
        with self.assertRaises(RetrieverFailure) as raised:
            self.fixture.retriever()
        self.assertEqual(raised.exception.code, "snapshot-refused")
        self.assertTrue(other)

    def test_hybrid_reports_the_mode_actually_used_and_the_similarity_floor(self):
        reader = self.fixture.retriever()
        calls = []
        original = reader._call
        reader._call = lambda method, path, **kw: (calls.append(kw.get("body")), original(method, path, **kw))[1]
        with self.assertRaises(RetrieverFailure):  # this scratch daemon has no embedding binding
            reader.search("rotation", limit=5, filters={"mode": "hybrid", "min_similarity": 0.4})
        self.assertEqual((calls[-1]["mode"], calls[-1]["min_similarity"]), ("hybrid", 0.4))
        found = reader.search("rotation", limit=5, filters={"mode": "lexical"})
        self.assertEqual((found.details["requested_mode"], found.details["actual_mode"], found.lane),
                         ("lexical", "lexical", "lexical"))


class AbsenceFailsClosed(DaemonCase):
    def setUp(self):
        self.fixture = self.instance({"orbit.md": "# Orbit\n\nKepler ellipse rotation.\n"}, correct=False)

    def test_a_result_that_is_not_lexical_is_refused_as_absence(self):
        reader = self.fixture.retriever()
        original = reader._query

        def query(*args, **kw):
            return {**original(*args, **kw), "actual_mode": "hybrid"}
        reader._query = query
        with self.assertRaises(RetrieverFailure) as raised:
            reader.absence("zzqqxx")
        self.assertEqual(raised.exception.code, "not-lexical")
        with self.assertRaises(RetrieverFailure):
            reader.absence("kepler", filters={"mode": "hybrid"})

    def test_a_document_docbank_has_not_read_is_served_locally_until_it_is(self):
        with mock.patch.object(self.fixture, "process"):  # docbank has not read this one
            _, version = self.fixture.add("lab.md", "# Lab\n\nFermentation notes.\n")
        record = self.fixture.reindex()
        self.assertEqual([(item["kind"], item["version_id"]) for item in record["local"]],
                         [("docbank-unread", version.version_id)])
        reader = self.fixture.retriever()
        self.assertEqual([hit.record["path"] for hit in reader.search("fermentation", limit=5).hits],
                         [self.fixture.paths["lab.md"]])
        self.assertEqual(reader.absence("fermentation")["classification"], "present-uncombined")
        self.assertEqual(reader.absence("zzqqxx")["classification"], "absent-corpus")
        self.fixture.process(version)
        record = self.fixture.reindex()
        self.assertEqual((len(record["documents"]), record["local"]), (2, []))
        self.assertEqual(self.fixture.retriever().absence("zzqqxx")["classification"], "absent-corpus")

    def test_a_snapshot_another_profile_read_never_reports_absence(self):
        reader = self.fixture.retriever()
        for read_by in (None, {**reader.record["read_by"], "fingerprint": "0" * 64}):
            reader.record = {**reader.record, "read_by": read_by}
            with self.assertRaises(RetrieverFailure) as raised:
                reader.absence("zzqqxx")
            self.assertEqual(raised.exception.code, "coverage-incomplete")


class WithdrawnEvidence(DaemonCase):
    def setUp(self):
        self.fixture = self.instance({"orbit.md": "# Orbit\n\nKepler ellipse rotation.\n",
                                      "garden.md": "# Garden\n\nTomato trellis rotation.\n"}, correct=False)

    def test_a_document_the_manifest_withdraws_is_stale_and_never_served_as_current(self):
        gone = self.path("orbit.md")
        self.fixture.config["renditions"] = [r for r in self.fixture.config["renditions"] if r["path"] != gone]
        self.fixture.save_config()
        reader = self.fixture.retriever()
        found = reader.search("rotation", limit=10)
        self.assertEqual({h.locator.partition("#")[0] for h in found.hits}, {self.path("garden.md")})
        self.assertEqual(reader.get(gone + "#orbit")["status"], "stale")
        self.assertEqual(reader.absence("kepler")["classification"], "absent-corpus")  # what is served, not the corpus
        with self.assertRaises(RetrieverFailure):
            reader.search("rotation", limit=5, filters={"path": gone})

    def test_a_version_docbank_trashed_is_not_served_and_its_text_is_not_read(self):
        node = self.fixture.versions["orbit.md"].document_id
        revision = self.fixture.client.call("GET", f"/api/v1/nodes/{node}").json()["revision"]
        self.fixture.client.call("POST", f"/api/v1/nodes/{node}/trash", headers={"If-Match": str(revision)},
                                 expect=(200, 204))
        reader = self.fixture.retriever()
        found = reader.search("rotation", limit=10)
        self.assertEqual({h.locator.partition("#")[0] for h in found.hits}, {self.path("garden.md")})
        with self.assertRaises(RetrieverFailure):
            reader.get(self.path("orbit.md") + "#orbit")

    def trash(self, name):
        node = self.fixture.versions[name].document_id
        revision = self.fixture.client.call("GET", f"/api/v1/nodes/{node}").json()["revision"]
        self.fixture.client.call("POST", f"/api/v1/nodes/{node}/trash", headers={"If-Match": str(revision)},
                                 expect=(200, 204))

    def test_a_version_trashed_before_its_first_publication_stays_out_of_the_local_fallback(self):
        """A mixed batch that spans a coverage chunk: read and unread versions, live and trashed, then a republish."""
        self.fixture.add("beta.md", "# Beta\n\nWithdrawnread rotation notes.\n")
        with mock.patch.object(self.fixture, "process"):  # docbank never reads these
            self.fixture.add("gamma.md", "# Gamma\n\nWithdrawnunread rotation notes.\n")
            self.fixture.add("delta.md", "# Delta\n\nUnreadlive rotation notes.\n")
        self.trash("beta.md"), self.trash("gamma.md")
        with mock.patch.object(docbank_snapshot, "COVERAGE_CHUNK", 2):
            record = self.fixture.reindex()
        served = {name: self.path(name) for name in ("orbit.md", "garden.md", "beta.md", "gamma.md", "delta.md")}
        self.assertEqual({item["path"] for item in record["documents"]}, {served["orbit.md"], served["garden.md"]})
        self.assertEqual({(item["path"], item["kind"]) for item in record["local"]},
                         {(served["delta.md"], "docbank-unread")})
        reader = self.fixture.retriever()
        for word in ("withdrawnread", "withdrawnunread"):
            self.assertEqual(reader.search(word, limit=5).hits, ())
            self.assertEqual(reader.absence(word)["classification"], "absent-corpus")
        self.assertEqual([hit.record["path"] for hit in reader.search("unreadlive", limit=5).hits], [served["delta.md"]])
        with self.assertRaises(RetrieverFailure):
            reader.get(served["gamma.md"] + "#gamma")
        again = self.fixture.reindex()  # a republish keeps the same answer
        self.assertEqual(({item["path"] for item in again["documents"]}, len(again["local"])), (
            {served["orbit.md"], served["garden.md"]}, 1))


class PublishCommand(DaemonCase):
    def test_the_command_publishes_the_snapshot_and_reports_counts_only(self):
        import io
        from contextlib import redirect_stdout
        fixture = self.instance({"orbit.md": "# Orbit\n\nKepler ellipse rotation.\n"}, correct=False)
        (fixture.root / "config").mkdir(exist_ok=True)
        (fixture.root / "config/docbank.local.json").write_text(
            '{"url": "%s", "api_key_file": "docbank.key"}' % self.daemon.url)
        key = fixture.root / "docbank.key"
        key.write_text(self.daemon.key)
        key.chmod(0o600)
        docbank_snapshot.location(fixture.db).unlink()
        out = io.StringIO()
        with redirect_stdout(out):
            code = docbank_snapshot.main(["--root", str(fixture.root), "--db", str(fixture.db), "publish"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["documents"], 1)
        self.assertNotIn("Kepler", out.getvalue())


class ReviewedDefects(DaemonCase):
    """Behavior pinned by the review of the first docbank Retriever commit."""

    def setUp(self):
        self.fixture = self.instance({"orbit.md": "# Orbit\n\nKepler ellipse rotation.\n\n## Moons\n\nIo rotation.\n"},
                                     correct=False)

    def test_an_outline_over_the_bound_is_refused_rather_than_returned_in_part(self):
        reader = self.fixture.retriever()
        with mock.patch("tools.substrate.docbank_reads.MAX_SECTIONS", 1):
            with self.assertRaises(RetrieverFailure) as raised:
                reader.outline(self.path("orbit.md"))
        self.assertEqual(raised.exception.code, "outline-capacity")

    def test_a_claim_in_a_parent_and_in_its_child_is_ambiguous_not_the_childs(self):
        fixture = self.instance({"orbit.md": "# Orbit\n\nThe moon rotates slowly.\n\n## Moons\n\nThe moon rotates slowly.\n"},
                                correct=False)
        reader = fixture.retriever()
        found = reader.resolve(self.path("orbit.md") + "#gone", claim="The moon rotates slowly.")
        self.assertEqual(found["status"], "missing")

    def test_a_claim_only_in_a_child_resolves_to_the_child(self):
        reader = self.fixture.retriever()
        found = reader.resolve(self.path("orbit.md") + "#gone", claim="Io rotation.")
        self.assertEqual((found["status"], found["resolved_anchor"]), ("resolved", "orbit/moons"))

    def test_a_lower_bound_is_reported_when_one_request_could_not_list_every_section(self):
        reader = self.fixture.retriever()
        with mock.patch("tools.substrate.docbank_retriever.PAGE", 1):
            found = reader.absence("rotation")
        self.assertIs(found["sections_matching_any_is_lower_bound"], True)
        self.assertIs(reader.absence("rotation")["sections_matching_any_is_lower_bound"], False)


class LocalRouting(DaemonCase):
    """Formats a docbank daemon cannot read (HTML here) are served from the local index inside the same search
    (Kata 3yvr). Everything is synthetic."""

    HTML = "<html><body><h1>Lab</h1><p>Sourdough fermentation rotation notes.</p></body></html>"

    def setUp(self):
        self.fixture = self.instance({
            "orbit.md": "# Orbit\n\nKepler ellipse. Shared rotation notes.\n",
            "garden.md": "# Garden\n\nTomato trellis. Rotation rotation compost.\n",
            "page.html": self.HTML}, correct=False)
        self.reader = self.fixture.retriever()
        self.calls = []
        original = self.reader._call
        self.reader._call = lambda method, path, **kw: (self.calls.append((method, path, kw.get("body"))),
                                                         original(method, path, **kw))[1]

    def paths(self, found):
        return [hit.locator.partition("#")[0] for hit in found.hits]

    def test_a_format_docbank_cannot_read_is_found_in_the_same_search(self):
        found = self.reader.search("sourdough", limit=5)
        self.assertEqual(self.paths(found), [self.path("page.html")])
        self.assertEqual(found.hits[0].record["backend"], "local")

    def test_a_local_document_is_never_sent_in_the_fence(self):
        self.reader.search("rotation", limit=10)
        sent = {version for _, path, body in self.calls if path == "/api/v1/search"
                for version in body["fence"]["content_version_ids"]}
        self.assertTrue(sent)
        self.assertNotIn(self.fixture.versions["page.html"].version_id, sent)
        self.assertEqual(sent, {self.fixture.versions[n].version_id for n in ("orbit.md", "garden.md")})

    def test_the_merged_ranking_follows_rank_position_and_is_stable(self):
        first = self.reader.search("rotation", limit=10)
        again = self.fixture.retriever().search("rotation", limit=10)
        self.assertEqual([hit.locator for hit in first.hits], [hit.locator for hit in again.hits])
        backends = [hit.record["backend"] for hit in first.hits]
        self.assertEqual(backends, ["docbank", "local", "docbank"])  # rank 1 of each list, then docbank's rank 2
        self.assertEqual(first.details["fusion"], "reciprocal-rank")
        self.assertEqual([hit.score for hit in first.hits], sorted((hit.score for hit in first.hits), reverse=True))

    def test_the_limit_applies_to_the_merged_list_and_the_counts_say_who_answered(self):
        found = self.reader.search("rotation", limit=2)
        self.assertEqual([hit.record["backend"] for hit in found.hits], ["docbank", "local"])
        backends = found.details["backends"]
        self.assertEqual((backends["docbank"]["documents"], backends["local"]["documents"]), (2, 1))
        self.assertTrue(found.details["requests"])  # docbank's fenced requests stay reported

    def test_a_term_is_absent_only_when_both_backends_say_so(self):
        self.assertEqual(self.reader.absence("sourdough")["classification"], "present-uncombined")  # local only
        self.assertEqual(self.reader.absence("kepler")["classification"], "present-uncombined")  # docbank only
        self.assertEqual(self.reader.absence("zzqqxx wwvvuu")["classification"], "absent-corpus")
        self.assertEqual(self.reader.absence("sourdough zzqqxx")["classification"], "absent-partial")

    def test_a_term_found_locally_needs_no_docbank_coverage_call(self):
        self.calls.clear()
        self.assertEqual(self.reader.absence("sourdough")["classification"], "present-uncombined")
        self.assertEqual([path for _, path, _ in self.calls if path == "/api/v1/coverage"], [])

    def test_a_local_path_filter_searches_only_the_local_index(self):
        found = self.reader.search("rotation", limit=5, filters={"path": self.path("page.html")})
        self.assertEqual(self.paths(found), [self.path("page.html")])
        self.assertEqual([path for _, path, _ in self.calls if path == "/api/v1/search"], [])

    def test_reads_of_a_local_document_use_the_local_reader(self):
        locator = self.reader.search("sourdough", limit=1).hits[0].locator
        self.calls.clear()
        packet = self.reader.get(locator)
        self.assertIn("Sourdough", packet["pieces"][0]["text"])
        self.assertEqual(self.reader.outline(self.path("page.html"))["path"], self.path("page.html"))
        self.assertEqual(self.reader.resolve(locator)["status"], "resolved")
        many = self.reader.get_many([locator])
        self.assertEqual(len(many["requests"]), 1)
        self.assertEqual(self.calls, [])

    def test_the_snapshot_marks_each_document_and_counts_them(self):
        record = docbank_snapshot.load(self.fixture.db)
        self.assertEqual(sorted(item["path"] for item in record["documents"]),
                         sorted([self.path("orbit.md"), self.path("garden.md")]))
        self.assertEqual([(item["path"], item["kind"]) for item in record["local"]], [(self.path("page.html"), "html")])
        self.assertEqual(docbank_snapshot.counts(record), {"docbank": 2, "local": 1, "local_formats": {"html": 1}})

    def test_a_document_that_is_not_a_selected_rendition_never_enters_the_local_side(self):
        ordinary = self.fixture.root / "documents/ordinary.md"
        ordinary.write_text("# Ordinary\n\nZephyrword only here.\n")
        self.fixture.config["documents"].append({"path": "documents/ordinary.md", "role": "doc", "context": []})
        self.fixture.reindex()
        reader = self.fixture.retriever()
        self.assertEqual(reader.search("zephyrword", limit=5).hits, ())
        self.assertEqual(reader.absence("zephyrword")["classification"], "absent-corpus")

    def test_a_fresh_low_confidence_local_path_is_an_empty_scope_under_the_exclude_floor(self):
        locator = self.reader.search("sourdough", limit=1).hits[0].locator
        with mock.patch.object(type(self.reader), "_low_paths",
                               return_value=({self.path("page.html")}, None, None)):
            found = self.reader.absence("sourdough", filters={"path": self.path("page.html"), "confidence": "exclude"})
        self.assertEqual((found["classification"], found["sections_matching_any"]), ("absent-corpus", 0))
        self.assertTrue(locator)

    def test_local_counts_never_make_the_docbank_lower_bound_claim(self):
        with mock.patch("tools.substrate.docbank_retriever.PAGE", 2):
            found = self.reader.absence("rotation")  # docbank: 2 sections (the cap), local: 1
        self.assertIs(found["sections_matching_any_is_lower_bound"], True)
        with mock.patch("tools.substrate.docbank_retriever.PAGE", 1):
            local_only = self.reader.absence("sourdough")  # docbank has none, local has 1 (the cap)
        self.assertIs(local_only["sections_matching_any_is_lower_bound"], False)


class StatusCounts(DaemonCase):
    def test_status_reports_how_many_documents_go_to_each_backend(self):
        import io
        from contextlib import redirect_stdout
        from tools.context_index import cli
        fixture = self.instance({"orbit.md": "# Orbit\n\nKepler ellipse rotation.\n",
                                 "page.html": LocalRouting.HTML}, correct=False)
        (fixture.root / "config/substrate.local.json").write_text('{"backend": "docbank"}')
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["--root", str(fixture.root), "--manifest", str(fixture.manifest), "--db", str(fixture.db),
                             "status"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["retrieval_backends"],
                         {"docbank": 1, "local": 1, "local_formats": {"html": 1}})
