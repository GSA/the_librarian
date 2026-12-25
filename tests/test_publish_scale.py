"""Publishing a cohort-sized selection manifest stays linear and bounded (Kata jysk).

Synthetic selections in temporary workspaces only. The diagnostic that builds them
(``tests/fixtures_publish.py``) is the fixture, so the numbers it prints and these tests
describe the same shape.
"""
from contextlib import closing
from pathlib import Path
import os
import tempfile
import unittest
from unittest import mock

from tools.context_index import context_index as index, renditions
from tests import fixtures_publish as bench
from tools.intake import cohort


def aged_stores():
    """Stand the freshness clock a few seconds ahead: files a fixture just wrote are not 'racily' new."""
    import time
    from tools.context_index import proof_cache
    return mock.patch.object(proof_cache, "_now_ns", lambda: time.time_ns() + 3 * 10 ** 9)


class PublishScaleTests(unittest.TestCase):
    @classmethod
    def build(cls, count):
        temp = tempfile.TemporaryDirectory()
        root = Path(temp.name) / "instance"
        root.mkdir()
        bench.build(root, count)
        return temp, root

    def test_a_cohort_sized_manifest_is_accepted_and_one_more_than_the_cap_is_not(self):
        self.assertEqual(renditions.MAX_SELECTIONS, 75000)
        api = index.rendition_api()
        api.validate_context = lambda context: None
        api.eligible = lambda path: True
        api.canonical_locator = lambda value: value

        def selections(count):
            return [{"path": f"data/extractions/.local/D{n + 1}/{'a' * 64}/extraction.json",
                     "sha256": "b" * 64, "receipt_id": f"D{n + 1}", "format": "text",
                     "context": ["documents/context.md"]} for n in range(count)]
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        renditions.validate({"renditions": selections(renditions.MAX_SELECTIONS)}, api, root=root)
        with self.assertRaises(index.IndexError_):
            renditions.validate({"renditions": selections(renditions.MAX_SELECTIONS + 1)}, api, root=root)

    def test_publish_serves_every_selection(self):
        temp, root = self.build(12)
        self.addCleanup(temp.cleanup)
        report = cohort.publish(root, policy_path=bench.POLICY, manifest=bench.MANIFEST)
        self.assertEqual(report["counts"], {"published": 1, "selections": 12})
        self.assertEqual(report["publication"], {"status": "succeeded", "available": True})
        with closing(index.readonly(root / cohort.DEFAULT_INDEX)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM rendition_documents").fetchone()[0], 12)

    def test_the_intent_identity_from_pins_equals_the_fully_verified_one(self):
        temp, root = self.build(6)
        self.addCleanup(temp.cleanup)
        config, checksum = index.load_manifest(root / bench.MANIFEST, root)
        full = index.metadata_expected(root, checksum, config)
        self.assertEqual(index.metadata_expected(root, checksum, config, pinned=True), full)

    def test_a_file_changed_while_the_index_builds_refuses_publication_and_leaves_no_index(self):
        for name in ("extraction", "original"):
            with self.subTest(file=name):
                temp, root = self.build(6)
                self.addCleanup(temp.cleanup)
                config, _ = index.load_manifest(root / bench.MANIFEST, root)
                target = root / (config["renditions"][0]["path"] if name == "extraction"
                                 else "sources/intake/bench-1/note.md")
                self.publish_tampering_after_store(root, target)
                self.assertFalse((root / cohort.DEFAULT_INDEX).exists())
                self.assertFalse(list((root / cohort.DEFAULT_INDEX).parent.glob(".*.build-*")))

    def publish_tampering_after_store(self, root, target):
        real_store = renditions.store

        def store_then_tamper(*args, **kwargs):
            real_store(*args, **kwargs)
            target.write_bytes(target.read_bytes() + b" ")
        with aged_stores(), mock.patch.object(renditions, "store", store_then_tamper):
            report = cohort.publish(root, policy_path=bench.POLICY, manifest=bench.MANIFEST)
        self.assertEqual(report["counts"]["published"], 0)

    def test_a_retained_file_changed_after_publishing_refuses_the_next_publication_and_keeps_the_index(self):
        # Same size, mtime restored: only ctime moves. The reused verification must not survive it.
        for name, rewrite in (("appended", lambda raw: raw + b" "), ("same size", lambda raw: raw[:-2] + b"X\n")):
            with self.subTest(change=name):
                temp, root = self.build(6)
                self.addCleanup(temp.cleanup)
                with aged_stores():
                    cohort.publish(root, policy_path=bench.POLICY, manifest=bench.MANIFEST)
                    published = (root / cohort.DEFAULT_INDEX).read_bytes()
                    config, _ = index.load_manifest(root / bench.MANIFEST, root)
                    target = root / config["renditions"][0]["path"]
                    before = target.stat()
                    target.write_bytes(rewrite(target.read_bytes()))
                    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
                    report = cohort.publish(root, policy_path=bench.POLICY, manifest=bench.MANIFEST)
                self.assertEqual(report["counts"]["published"], 0)
                self.assertEqual((root / cohort.DEFAULT_INDEX).read_bytes(), published)

    def test_a_directory_swapped_for_a_symlink_to_itself_refuses_the_next_publication(self):
        # Every file keeps its device, inode, size and times; only the path to it changed.
        for label, directory in (("original", lambda root, item: root / "sources/intake/bench-1"),
                                 ("extraction", lambda root, item: (root / item["path"]).parent)):
            with self.subTest(directory=label):
                temp, root = self.build(6)
                self.addCleanup(temp.cleanup)
                with aged_stores():
                    cohort.publish(root, policy_path=bench.POLICY, manifest=bench.MANIFEST)
                    published = (root / cohort.DEFAULT_INDEX).read_bytes()
                    config, _ = index.load_manifest(root / bench.MANIFEST, root)
                    folder = directory(root, config["renditions"][0])
                    moved = folder.with_name(folder.name + "-moved")
                    folder.rename(moved)
                    folder.symlink_to(moved)
                    report = cohort.publish(root, policy_path=bench.POLICY, manifest=bench.MANIFEST)
                self.assertEqual(report["counts"]["published"], 0)
                self.assertEqual((root / cohort.DEFAULT_INDEX).read_bytes(), published)


if __name__ == "__main__":
    unittest.main()
