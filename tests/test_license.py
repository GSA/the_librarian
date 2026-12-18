"""The license ships with the release and with the adapter package."""

import tomllib
import unittest

from tools import package
from tests.support import ROOT

ADAPTER = ROOT / "tools" / "context-mcp"


class LicenseTests(unittest.TestCase):
    def test_adapter_metadata_declares_cc0_and_ships_the_license(self):
        project = tomllib.loads((ADAPTER / "pyproject.toml").read_text())["project"]
        self.assertEqual(project["license"], "CC0-1.0")
        self.assertEqual(project["license-files"], ["LICENSE.md"])
        # setuptools cannot reach above the package directory, so the adapter carries an identical copy.
        self.assertEqual((ADAPTER / "LICENSE.md").read_bytes(), (ROOT / "LICENSE.md").read_bytes())

    def test_license_files_are_packaged(self):
        paths = dict(package.release_paths(ROOT))
        for name in ("LICENSE.md", "tools/context-mcp/LICENSE.md"):
            self.assertIn(name, paths)


if __name__ == "__main__":
    unittest.main()
