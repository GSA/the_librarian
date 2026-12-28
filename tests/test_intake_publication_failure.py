"""A failed publication says why, does not look like success, and a later pass recovers it (Kata wpv2).

Synthetic cohort (``tests.test_intake_cohort``). Audience: operators; these check outcomes: the reason code,
the exit status, what readers see, and how many times a later pass tries again.
"""
import contextlib
import io
import json
import unittest
from unittest import mock

from tests import test_intake_cohort as base
from tools.context_index import context_index as index, proof_cache
from tools.intake import cohort, store

SECRET = "documents/secret-customer-name.md"
ARGV = ["publish", "--policy", "config/standing-policy.local.json", "--manifest", "config/selection.local.json"]


class PublicationFailureTests(base.QualifyCase):
    def setUp(self):
        super().setUp()
        self.transport, _ = self._transport()
        with mock.patch.object(cohort, "_publish", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self._qualify(self.transport)  # reviews and selections saved; nothing published yet

    def publish(self):
        return cohort.publish(self.root, policy_path="config/standing-policy.local.json",
                              manifest="config/selection.local.json")

    def command(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cohort.main([ARGV[0], "--root", str(self.root), *ARGV[1:]])
        return code, json.loads(out.getvalue())

    def requests(self):
        return [c for c in store.correlation_ids(self.root) if c.startswith("publish-")]

    def failing(self, message):
        return mock.patch.object(index, "build", side_effect=index.IndexError_(message))

    def test_a_failed_publication_names_its_check_without_document_text_and_is_not_success(self):
        with self.failing(f"Manifest changed during build; {SECRET}"):
            code, report = self.command()
        self.assertEqual(code, 1)
        self.assertEqual(report["counts"]["published"], 0)
        self.assertEqual(report["publication"], {"status": "blocked", "available": False, "code": "publish-manifest-changed"})
        self.assertNotIn(SECRET, json.dumps(store.inspect(self.root, self.requests()[0])))
        self.assertFalse((self.root / cohort.DEFAULT_INDEX).exists())

    def test_qualify_reports_and_exits_nonzero_when_its_publication_failed(self):
        with self.failing("Index integrity check failed"), mock.patch.object(
                cohort, "_inbox_report", side_effect=lambda args: self._qualify(self.transport)):
            report = self._qualify(self.transport)
            self.assertEqual(report["counts"]["publication"]["code"], "publish-integrity")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cohort.main(["qualify", "--root", str(self.root), "--inbox", str(self.inbox), "--system", "inbox",
                                    "--actor", "a", "--policy", "config/standing-policy.local.json",
                                    "--manifest", "config/selection.local.json", "--model", "m",
                                    "--models-config", str(self.root / "m.json"), "--context", "documents/context.md"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())["counts"]["publication"]["status"], "blocked")

    def test_a_later_pass_recovers_a_publication_that_failed_for_a_moving_input(self):
        with self.failing("Source, engine, or coverage inputs changed during build; prior index preserved"):
            self.assertEqual(self.publish()["publication"]["code"], "publish-inputs-changed")
        self.assertEqual(len(self.requests()), 1)
        code, report = self.command()
        self.assertEqual((code, report["counts"]["published"]), (0, 1))
        self.assertEqual(len(self.requests()), 2)
        self.assertTrue((self.root / cohort.DEFAULT_INDEX).is_file())

    def test_a_lock_that_stays_busy_is_retried_within_the_attempt_limit_then_stops_visibly(self):
        with self.failing("Another build holds this database's publication lock"):
            for _ in range(8):
                report = self.publish()
        stage = store.inspect(self.root, self.requests()[0])["stages"][0]
        self.assertEqual((stage["status"], len(stage["attempts"])), ("dead-letter", 3))
        self.assertEqual(report["publication"], {"status": "dead-letter", "available": False, "code": "publish-locked"})
        self.assertEqual(self.command()[0], 1)

    def test_a_publication_lock_held_by_a_real_build_is_retried_within_the_attempt_limit(self):
        db = self.root / cohort.DEFAULT_INDEX
        with index.publication_lock(db):
            for _ in range(6):
                report = self.publish()
        stage = store.inspect(self.root, self.requests()[0])["stages"][0]
        self.assertEqual((stage["status"], len(stage["attempts"]), stage["attempts"][-1]["code"]),
                         ("dead-letter", 3, "native-busy"))
        self.assertEqual(report["publication"]["code"], "native-busy")

    def test_a_fresh_index_without_the_lookup_indexes_gets_them_when_its_stage_runs(self):
        import sqlite3
        from tools.context_index import lookup_indexes
        from tools.intake import runner
        self.assertEqual(self.publish()["counts"]["published"], 1)
        db = self.root / cohort.DEFAULT_INDEX
        with contextlib.closing(sqlite3.connect(db)) as c:
            for name in lookup_indexes.INDEXES:
                c.execute(f"DROP INDEX {name}")
            c.commit()
        before = db.read_bytes()
        store.stage_request(self.root, "again", [{"id": "publish", "kind": "publication", "operation": "index-build",
                                                  "arguments": {"manifest": "config/selection.local.json",
                                                                "db": str(cohort.DEFAULT_INDEX)}}])
        stage = runner.run(self.root, "again", "publish")["stages"][0]
        self.assertEqual((stage["status"], stage["evidence"]["publication"]["mode"]), ("succeeded", "unchanged"))
        with contextlib.closing(sqlite3.connect(db)) as c:
            names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertTrue(set(lookup_indexes.INDEXES) <= names)
        self.assertNotEqual(db.read_bytes(), before)

    def test_a_moving_input_that_never_settles_stops_after_the_revision_limit(self):
        with self.failing("Manifest changed during build"):
            for _ in range(12):
                report = self.publish()
        self.assertEqual(len(self.requests()), 5)
        self.assertEqual(report["publication"]["code"], "publish-manifest-changed")

    def test_a_real_input_error_stops_and_is_not_retried(self):
        with self.failing(f"Publication refused: 1 selected file(s) differ; {SECRET}"):
            for _ in range(3):
                report = self.publish()
        self.assertEqual(report["publication"]["code"], "publish-files-differ")
        self.assertEqual(len(self.requests()), 1)

    def test_a_toolkit_update_during_publication_fails_it_early_and_a_later_pass_recovers(self):
        real, changed = index.build, []

        def update_toolkit_then_build(*args, **kwargs):
            changed.append(1)
            return real(*args, **kwargs)
        original = proof_cache._code

        def code():
            return original() + ("-updated" if changed else "")
        with mock.patch.object(proof_cache, "_code", code), \
                mock.patch.object(index, "build", update_toolkit_then_build):
            report = self.publish()
        self.assertEqual(report["publication"]["code"], "toolkit-changed")
        self.assertEqual(report["counts"]["published"], 0)
        self.assertFalse((self.root / cohort.DEFAULT_INDEX).exists())  # readers still have the old (here: no) index
        self.assertEqual(self.publish()["counts"]["published"], 1)

if __name__ == "__main__":
    unittest.main()
