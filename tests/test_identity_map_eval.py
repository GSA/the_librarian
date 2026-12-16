"""Kata 0ga7 before/after eval: binding the local backend changes no catalog, index or audit result.

The golden is ``python -m tests.identity_map_eval --base`` output recorded on the commit before the map."""
import json
from pathlib import Path
import unittest

from tests import identity_map_eval

GOLDEN = Path(__file__).parent / "identity_map_eval_golden.json"


class IdentityMapEval(unittest.TestCase):
    def test_the_base_facts_equal_the_ones_recorded_before_the_map(self):
        self.maxDiff = None
        self.assertEqual(identity_map_eval.base_report(), json.loads(GOLDEN.read_text()))

    def test_binding_and_rebinding_the_local_backend_leaves_every_fact_unchanged(self):
        report = identity_map_eval.report()
        self.assertEqual(report["bound"], report["base"])
        self.assertEqual(report["base"], json.loads(GOLDEN.read_text()))
        self.assertEqual((report["bindings"], report["rebind_changed"], report["reads_verified"],
                          report["store_audit_clean"], report["store_audit_checked_more"]), (2, 0, True, True, True))


if __name__ == "__main__":
    unittest.main()
