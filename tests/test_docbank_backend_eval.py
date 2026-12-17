"""Kata 34vb eval gate: every synthetic Collector version binds with a matching hash, on each backend."""
import unittest

from tests import docbank_backend_eval, docbank_daemon


class DocbankBackendEval(unittest.TestCase):
    def test_every_version_binds_with_a_matching_hash_and_nothing_mismatches(self):
        result = docbank_backend_eval.report()
        total = sum(len(v) for v in docbank_backend_eval.ORIGINS.values())
        names = ["local"] + (["docbank"] if docbank_daemon.binary() else [])
        for name in names:
            with self.subTest(backend=name):
                found = result[name]
                self.assertEqual((found["versions"], found["bound"], found["mismatches"], found["percent_bound_matching"]),
                                 (total, total, 0, 100.0))
                self.assertEqual((found["supersession_checked"], found["percent_supersession_correct"]), (total, 100.0))
        if "docbank" in names:
            self.assertEqual(result["docbank"]["percent_receipts_recoverable"], 100.0)
            self.assertIs(result["docbank"]["supersession_chain_kept"], True)
        else:
            self.assertFalse(result["docbank"]["available"])


if __name__ == "__main__":
    unittest.main()
