"""The instance's one backend setting (``config/substrate.local.json``): default, exception, refusal and rollback."""

import json
import tempfile
import unittest
from pathlib import Path

from tools.substrate import registry
from tests import docbank_daemon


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
