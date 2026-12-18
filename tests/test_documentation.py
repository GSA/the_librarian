"""Documentation paths and links resolve inside the release."""

import re
import unittest

from tools import package
from tests.support import ROOT


class Documentation(unittest.TestCase):
    def test_component_map_paths_are_packaged(self):
        readme = (ROOT / "README.md").read_text()
        manifest = dict(package.release_paths(ROOT))
        for path in re.findall(r"`((?:tools|tests|docs)/[^` ]+/?)`", readme):
            if ".local" not in path:
                with self.subTest(path=path):
                    prefix = path.rstrip("/") + "/"
                    self.assertTrue(path in manifest or any(item.startswith(prefix) for item in manifest), path)

    def test_librarian_identity_and_role_documents_are_packaged(self):
        paths = dict(package.release_paths(ROOT))
        self.assertTrue({
            "ROADMAP.md", "agents/librarian.md", "agents/contributions.md",
            "agents/refiner.md", "agents/coder.md",
        }.issubset(paths))

    def test_relative_document_links_are_packaged(self):
        paths = dict(package.release_paths(ROOT))
        for name, source in paths.items():
            if source.suffix != ".md":
                continue
            for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", source.read_text()):
                if "://" in target or target.startswith("#"):
                    continue
                linked = (source.parent / target.split("#", 1)[0]).resolve()
                with self.subTest(document=name, target=target):
                    self.assertIn(linked.relative_to(ROOT).as_posix(), paths)


if __name__ == "__main__":
    unittest.main()
