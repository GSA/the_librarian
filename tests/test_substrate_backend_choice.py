"""The instance's one backend setting (``config/substrate.local.json``): default, exception, refusal and rollback."""

import json
import tempfile
import unittest
from pathlib import Path

from tools.substrate import registry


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

    def test_a_leftover_docbank_choice_is_refused_and_never_switches_the_backend(self):
        for value in ({"backend": "docbank"}, {"backend": "docbank", "local_capabilities": ["extractor"]}):
            with self.subTest(value=value):
                self.write(value)
                for call in (lambda: registry.settings(self.root), lambda: registry.configured("retriever", self.root)):
                    with self.assertRaisesRegex(ValueError, "docbank backend, which is no longer supported"):
                        call()

    def test_the_local_choice_is_accepted_and_anything_else_is_refused_rather_than_guessed(self):
        self.write({"backend": "local"})
        self.assertEqual(registry.configured("backup", self.root), "local")
        for value in ({"backend": "docbamk"}, {"backend": "local", "local_capabilities": ["extractor"]},
                      {"backend": "local", "x": 1}, {}, "not json", []):
            with self.subTest(value=value):
                self.write(value)
                with self.assertRaises(ValueError):
                    registry.settings(self.root)

    def test_the_command_lines_refuse_a_leftover_docbank_choice(self):
        import contextlib
        import io
        from tools import backups, instance_backup
        self.write({"backend": "docbank"})
        for main, command in ((instance_backup.main, ["inspect", str(self.root / "x")]), (backups.main, ["status"])):
            with self.subTest(main=main.__module__):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(main(["--root", str(self.root), *command]), 1)
                self.assertIn("no longer supported", err.getvalue())


if __name__ == "__main__":
    unittest.main()
