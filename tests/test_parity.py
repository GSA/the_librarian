"""The docbank parity gate (Kata 8v3h): a healthy instance flips, each injected fault holds the flip on its own
check, and the instance's backend choice is one edit with at most one per-capability exception."""
import json
from pathlib import Path
import tempfile
import unittest
import unittest.mock

from tests import docbank_daemon, parity_eval
from tools.substrate import parity, registry
from tools.substrate.errors import SubstrateFailure


class Decision(unittest.TestCase):
    def test_every_check_passing_flips_one_port_failing_keeps_that_port_local_and_more_hold(self):
        ok = {"pass": True}
        bad = {"pass": False}
        every = {name: ok for name in parity.CHECKS}
        self.assertEqual(parity.decide(every), ("flip", []))
        self.assertEqual(parity.decide({**every, "extraction": bad}), ("flip-except:extractor", ["extraction"]))
        self.assertEqual(parity.decide({**every, "anchors": bad, "retrieval": bad})[0], "flip-except:retriever")
        self.assertEqual(parity.decide({**every, "identity": bad, "extraction": bad})[0], "hold")


class Fakes:
    """Retrievers that answer from a script, for the checks that need no daemon."""

    class Backend:
        def __init__(self, resolve, text="", search=None):
            self._resolve, self._text, self._search = resolve, text, search

        def resolve(self, locator, claim=None, **_):
            return self._resolve(locator)

        def get(self, locator, **_):
            return {"pieces": [{"text": self._text}]}

        def search(self, query, *, limit, filters=None):
            return self._search(filters)


def resolved(anchor, digest):
    return {"status": "resolved", "tier": "anchor", "resolved_locator": "doc.md#" + anchor,
            "resolved_anchor": anchor, "content_sha256": digest}


class Citations(unittest.TestCase):
    def check(self, local, docbank, citations):
        ctx = parity.Context(None, None, None, None, local, docbank, None, None)
        with unittest.mock.patch.object(parity, "_stored", return_value=(None, [])):
            return parity.anchors(ctx, citations)

    def test_a_claimless_citation_that_moved_to_other_text_is_not_accepted(self):
        local = Fakes.Backend(lambda locator: resolved("a", "1" * 64))
        moved = Fakes.Backend(lambda locator: resolved("b", "2" * 64))
        same = Fakes.Backend(lambda locator: resolved("a", "1" * 64))
        pin = [{"locator": "doc.md#a"}]
        self.assertFalse(self.check(local, moved, pin)["pass"])
        self.assertTrue(self.check(local, same, pin)["pass"])

    def test_a_claim_in_any_script_must_be_held_by_the_section_and_an_empty_claim_proves_nothing(self):
        local = Fakes.Backend(lambda locator: resolved("a", "1" * 64))
        for text, claim, passes in (("東京の天気は晴れ", "東京の天気", True), ("大阪の天気は雨", "東京の天気", False),
                                    ("anything at all", "!!!", False)):
            with self.subTest(claim=claim):
                docbank = Fakes.Backend(lambda locator: resolved("a", "1" * 64), text=text)
                self.assertEqual(self.check(local, docbank, [{"locator": "doc.md#a", "claim": claim}])["pass"], passes)

    def test_an_outage_is_a_failed_check_and_only_a_refusal_to_resolve_fails_closed(self):
        def down(locator):
            raise SubstrateFailure("backend-unavailable")

        def gone(locator):
            raise SubstrateFailure("refused")
        local = Fakes.Backend(lambda locator: resolved("a", "1" * 64))
        pin = [{"locator": "doc.md#a"}]
        with self.assertRaises(SubstrateFailure):
            self.check(local, Fakes.Backend(down), pin)
        closed = self.check(local, Fakes.Backend(gone), pin)
        self.assertEqual((closed["failed_closed"], closed["wrong_binds"]), (1, 0))
        self.assertEqual(parity._guarded(parity.anchors, parity.Context(None, None, None, None, local,
                                                                       Fakes.Backend(down), None, None), pin)["pass"], False)


class Probes(unittest.TestCase):
    def test_extraction_text_in_another_script_is_not_equivalent_to_other_text(self):
        self.assertTrue(parity._equivalent("東京の天気", "東京の天気！"))
        self.assertFalse(parity._equivalent("東京の天気", "大阪の天気"))
        self.assertFalse(parity._equivalent("!!!", "???"))

    def test_a_search_the_backend_refuses_is_counted_not_read_as_no_hits(self):
        def refuse(filters):
            if filters.get("confidence") == "exclude":
                raise SubstrateFailure("refused")
            return type("R", (), {"hits": ()})()
        failed = []
        backend = Fakes.Backend(None, search=refuse)
        self.assertEqual(parity._below_floor(backend, [{"id": "c", "query": "q", "k": 5}], failed), 0)
        self.assertEqual(failed, ["c"])


class InstanceChoice(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "config").mkdir()

    def write(self, value):
        (self.root / registry.SUBSTRATE_FILE).write_text(value if isinstance(value, str) else json.dumps(value))

    def test_an_instance_without_the_file_stays_on_the_local_backends(self):
        self.assertEqual({port: registry.configured(port, self.root) for port in registry.PORTS},
                         dict.fromkeys(registry.PORTS, "local"))

    def test_one_setting_moves_every_port_and_one_named_port_may_stay_local(self):
        self.write({"backend": "docbank"})
        self.assertEqual({port: registry.configured(port, self.root) for port in registry.PORTS},
                         dict.fromkeys(registry.PORTS, "docbank"))
        self.write({"backend": "docbank", "local_capabilities": ["extractor"]})
        self.assertEqual(registry.configured("extractor", self.root), "local")
        self.assertEqual(registry.configured("retriever", self.root), "docbank")

    def test_anything_else_is_refused_rather_than_guessed(self):
        for value in ({"backend": "docbamk"}, {"backend": "docbank", "local_capabilities": ["extractor", "retriever"]},
                      {"backend": "docbank", "local_capabilities": ["search"]},
                      {"backend": "local", "local_capabilities": ["extractor"]}, {"backend": "docbank", "x": 1},
                      "not json", []):
            with self.subTest(value=value):
                self.write(value)
                with self.assertRaises(ValueError):
                    registry.settings(self.root)


@unittest.skipUnless(docbank_daemon.binary(), docbank_daemon.SKIP)
class Gate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = parity_eval.report()["after"]

    def test_a_healthy_instance_passes_every_check_the_daemon_build_can(self):
        healthy = self.result["healthy"]
        self.assertEqual(healthy["identity"], {"qualified_versions": 12, "bound": 12, "hash_mismatches": 0})
        self.assertEqual((healthy["anchors"]["wrong_binds"], healthy["corrections"]["locator_missing_after_flip"]), (0, 0))
        self.assertEqual(healthy["retrieval"]["docbank"]["leakage"], 0)
        self.assertEqual(self.result["qualified-extractor"]["decision"], "flip")

    def test_each_injected_fault_holds_the_flip_on_its_own_check(self):
        for fault, check in (("altered-bank-bytes", "identity"), ("citation-resolves-elsewhere", "anchors"),
                             ("search-finds-nothing", "retrieval"), ("hit-from-unselected-document", "retrieval"),
                             ("other-extracted-text", "extraction"), ("other-confidence-reasons", "extraction")):
            with self.subTest(fault=fault):
                self.assertIn(check, self.result[fault]["failing"])
                self.assertNotEqual(self.result[fault]["decision"], "flip")

    def test_the_report_holds_numbers_only(self):
        self.assertNotIn("documents/", json.dumps(self.result))


@unittest.skipUnless(docbank_daemon.binary(), docbank_daemon.SKIP)
class ReadOnly(unittest.TestCase):
    def test_reading_an_unprocessed_original_fails_and_starts_no_processing(self):
        import hashlib
        daemon = docbank_daemon.Daemon(extra_config=docbank_daemon.RENDITION_CONFIG)
        self.addCleanup(daemon.stop)
        store = registry.document_store("docbank", url=daemon.url, api_key=daemon.key)
        raw = b"# Unprocessed\n\nsynthetic text\n"
        version = store.put(raw, expected_sha256=hashlib.sha256(raw).hexdigest(),
                            provenance={"origin_key": "receipt:readonly-0001", "name": "x.md"})
        reader = registry.extractor("docbank", url=daemon.url, api_key=daemon.key,
                                    profile=docbank_daemon.RENDITION_PROFILE)
        selector = {"node_id": int(version.document_id), "content_version_id": version.version_id,
                    "profile": docbank_daemon.RENDITION_PROFILE}
        with self.assertRaises(SubstrateFailure) as raised:
            reader.published(version, raw, format="mhtml", name="x.md")
        self.assertEqual(raised.exception.code, "no-rendition")
        self.assertIsNone(reader._select(selector))  # nothing was built behind the read
        with self.assertRaises(SubstrateFailure):  # a second read still builds nothing
            reader.published(version, raw, format="mhtml", name="x.md")
        self.assertIsNone(reader._select(selector))


@unittest.skipUnless(docbank_daemon.binary(), docbank_daemon.SKIP)
class Flip(unittest.TestCase):
    def test_one_edit_moves_search_to_docbank_and_removing_it_returns_to_local(self):
        import contextlib
        import io
        from tests.docbank_retriever_fixture import Instance
        from tools.context_index import cli
        daemon = docbank_daemon.Daemon(extra_config=docbank_daemon.RENDITION_CONFIG)
        self.addCleanup(daemon.stop)
        fixture = Instance()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.start(daemon, {"a.md": "# Notes\n\nOverview of lattice handling.\n"})
        root = fixture.root

        def search():
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["--root", str(root), "search", "lattice"]), 0)
            return json.loads(out.getvalue())

        self.assertNotIn("docbank", search()["hits"][0])
        (root / "config/docbank.local.json").write_text(json.dumps(
            {"url": daemon.url, "api_key_file": str(daemon.key_file()), "extraction_profile": docbank_daemon.RENDITION_PROFILE}))
        (root / registry.SUBSTRATE_FILE).write_text(json.dumps({"backend": "docbank"}))
        self.assertIn("docbank", search()["hits"][0])
        (root / registry.SUBSTRATE_FILE).unlink()
        self.assertNotIn("docbank", search()["hits"][0])


if __name__ == "__main__":
    unittest.main()
