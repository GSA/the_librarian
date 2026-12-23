"""Format-coverage matrix: a capability is ``qualified`` only when a named fixture exercised that exact extractor.

Registry semantics are tested with small synthetic registries; the shipped registry runs its real,
synthetic fixtures. Runtimes that are not provisioned here (Docling, LibreOffice) must read
``unsupported`` rather than pass; CI runs the full report with LibreOffice (libreoffice.yml).
"""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests.support import ROOT
from tools import format_coverage as coverage
from tools.extraction import extract, office_runtime


def fixture(name, check=None, slow=False):
    calls = []

    def run(scratch):
        calls.append(name)
        if check:
            check(scratch)
    return coverage.Fixture(name, run, slow=slow), calls


def entry(name="widget", runtime=None, **capabilities):
    return coverage.Extractor("widget", name, lambda root: "f" * 64, runtime, capabilities)


def available(root):
    return {"available": True, "code": None, "action": None}


def missing(root):
    return {"available": False, "code": "needs-widget-runtime", "action": "Install the widget runtime."}


def state_of(report, capability, extractor="widget"):
    found = next(item for item in report["extractors"] if item["extractor"] == extractor)
    return found["capabilities"][capability]


class StateTests(unittest.TestCase):
    def evaluate(self, registry, probes=None, **options):
        return coverage.evaluate(ROOT, registry=registry, probes=probes or {}, **options)

    def test_a_missing_runtime_is_unsupported_and_its_fixture_is_not_run(self):
        probe, calls = fixture("widget-text-1")
        report = self.evaluate([entry(runtime="widget", text=probe)], {"widget": missing})
        result = state_of(report, "text")
        self.assertEqual((result["state"], result["code"]), ("unsupported", "needs-widget-runtime"))
        self.assertEqual(calls, [])

    def test_a_capability_declared_without_a_fixture_is_unqualified(self):
        report = self.evaluate([entry(text=None)])
        result = state_of(report, "text")
        self.assertEqual((result["state"], result["code"], result["fixture"]), ("unqualified", "no-fixture", None))

    def test_a_passing_fixture_makes_the_capability_qualified_and_names_the_fixture(self):
        probe, calls = fixture("widget-text-1")
        report = self.evaluate([entry(runtime="widget", text=probe)], {"widget": available})
        result = state_of(report, "text")
        self.assertEqual((result["state"], result["fixture"]), ("qualified", "widget-text-1"))
        self.assertEqual(calls, ["widget-text-1"])

    def test_a_failing_fixture_is_unqualified_with_its_reason_and_never_raises(self):
        def broken(scratch):
            raise ValueError("expected sentence absent")
        probe, _ = fixture("widget-text-1", broken)
        result = state_of(self.evaluate([entry(text=probe)]), "text")
        self.assertEqual((result["state"], result["code"]), ("unqualified", "fixture-failed"))
        self.assertIn("ValueError: expected sentence absent", result["detail"])

    def test_an_undeclared_capability_is_not_applicable(self):
        probe, _ = fixture("widget-text-1")
        report = self.evaluate([entry(text=probe)])
        self.assertEqual(state_of(report, "pages")["state"], "not_applicable")
        self.assertEqual(state_of(report, "expand")["state"], "not_applicable")

    def test_one_fixture_serving_two_capabilities_runs_once(self):
        probe, calls = fixture("widget-both-1")
        report = self.evaluate([entry(text=probe, pages=probe)])
        self.assertEqual([state_of(report, c)["state"] for c in ("text", "pages")], ["qualified"] * 2)
        self.assertEqual(calls, ["widget-both-1"])

    def test_skipping_slow_fixtures_never_reports_them_qualified(self):
        probe, calls = fixture("widget-slow-1", slow=True)
        result = state_of(self.evaluate([entry(text=probe)], skip_slow=True), "text")
        self.assertEqual((result["state"], result["code"]), ("unqualified", "fixture-not-run"))
        self.assertEqual(calls, [])

    def test_no_run_leaves_every_fixture_unrun_but_still_reports_unsupported_runtimes(self):
        probe, calls = fixture("widget-text-1")
        report = self.evaluate([entry(runtime="widget", text=probe, detect=probe)], {"widget": missing},
                               skip_all=True)
        self.assertEqual(state_of(report, "text")["state"], "unsupported")
        result = state_of(report, "detect")
        self.assertEqual((result["state"], result["code"]), ("unqualified", "fixture-not-run"))
        self.assertEqual(calls, [])

    def test_a_probe_that_raises_makes_the_runtime_unsupported(self):
        def broken(root):
            raise OSError("probe exploded")
        probe, calls = fixture("widget-text-1")
        report = self.evaluate([entry(runtime="widget", text=probe)], {"widget": broken})
        result = state_of(report, "text")
        self.assertEqual((result["state"], result["code"]), ("unsupported", "runtime-probe-failed"))
        self.assertEqual(calls, [])

    def test_the_report_summarizes_states_and_binds_each_extractor_to_its_fingerprint(self):
        probe, _ = fixture("widget-text-1")
        report = self.evaluate([entry(text=probe), entry("other", text=None)])
        self.assertEqual(report["summary"], {"qualified": 1, "unqualified": 1, "unsupported": 0,
                                             "not_applicable": 10})
        self.assertEqual({item["fingerprint"] for item in report["extractors"]}, {"f" * 64})
        self.assertEqual(report["schema"], coverage.SCHEMA)

    def test_a_fixture_runs_in_a_private_scratch_directory_that_is_removed_afterwards(self):
        seen = []

        def check(scratch):
            seen.append(scratch.work)
            self.assertEqual(oct(scratch.work.stat().st_mode & 0o777), "0o700")
            (scratch.work / "file").write_text("x")
        probe, _ = fixture("widget-text-1", check)
        self.assertEqual(state_of(self.evaluate([entry(text=probe)]), "text")["state"], "qualified")
        self.assertFalse(seen[0].exists())


class RegistryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = coverage.evaluate(ROOT, skip_slow=True)
        cls.by_name = {item["extractor"]: item for item in cls.report["extractors"]}

    def test_every_shipped_format_has_a_registered_extractor(self):
        formats = {item["format"] for item in self.report["extractors"]}
        self.assertEqual(formats, {"text", "gemini-txt", "mhtml", "odt", "docx", "xlsx", "pptx", "vsdx", "rtf",
                                   "office-legacy", "pdf", "image", "zip", "tar"})

    def test_stdlib_extractors_are_qualified_by_their_own_fixtures(self):
        for name, item in self.by_name.items():
            if item["runtime"]["name"] is not None:
                continue
            for capability, result in item["capabilities"].items():
                with self.subTest(extractor=name, capability=capability):
                    self.assertIn(result["state"], {"qualified", "not_applicable"}, result)
                    if result["state"] == "qualified":
                        self.assertTrue(result["fixture"])

    def test_runtime_extractors_follow_their_runtime_and_are_never_qualified_without_it(self):
        for name, item in self.by_name.items():
            if item["runtime"]["name"] is None:
                continue
            for capability, result in item["capabilities"].items():
                with self.subTest(extractor=name, capability=capability):
                    if result["state"] == "not_applicable":
                        continue
                    if not item["runtime"]["available"] and capability in coverage.RUNTIME_GATED:
                        self.assertEqual(result["state"], "unsupported")
                        self.assertTrue(item["runtime"]["code"])
                    else:
                        self.assertIn(result["state"], {"qualified", "unqualified"})

    def test_the_matrix_declares_exactly_what_the_local_extractor_claims(self):
        from tools.substrate.local_extractor import LocalExtractor
        for format_name, claimed in LocalExtractor().capabilities().items():
            declared = set().union(*(item.capabilities for item in coverage.REGISTRY if item.format == format_name))
            self.assertEqual(declared, set(claimed), format_name)

    def test_fingerprints_are_the_extractors_own_identity_hashes(self):
        self.assertEqual(self.by_name["text-reader"]["fingerprint"], extract.fingerprint(ROOT, "text"))
        self.assertEqual(self.by_name["odt-reader"]["fingerprint"], extract.fingerprint(ROOT, "odt"))
        self.assertEqual(len({item["fingerprint"] for item in self.by_name.values()}) > 1, True)

    def test_a_fixture_name_is_unique_to_one_claim_set_and_versioned(self):
        names = [r["fixture"] for item in self.by_name.values() for r in item["capabilities"].values()
                 if r["fixture"]]
        self.assertTrue(all(name[-2] == "-" and name[-1].isdigit() for name in names), names)


class UnprovisionedRuntimeTests(unittest.TestCase):
    """The real registry on a host with neither runtime: every runtime-gated capability is ``unsupported``."""

    def test_missing_docling_and_libreoffice_runtimes_make_their_extractors_unsupported(self):
        with tempfile.TemporaryDirectory() as empty, \
                mock.patch.dict(os.environ, {"LIBRARIAN_DOCLING_PYTHON": empty + "/none/python",
                                             "LIBRARIAN_DOCLING_ARTIFACTS": empty + "/none/models"}), \
                mock.patch.object(office_runtime, "locate", return_value=None):
            report = coverage.evaluate(ROOT, skip_slow=True)
        by_name = {item["extractor"]: item for item in report["extractors"]}
        for name, code in (("pdf-pages-text-layer", "docling-not-provisioned"),
                           ("pdf-pages-ocr", "docling-not-provisioned"),
                           ("image-ocr", "docling-not-provisioned"),
                           ("converter-office-legacy", "needs-converter-runtime")):
            for capability in coverage.RUNTIME_GATED:
                cell = by_name[name]["capabilities"][capability]
                if cell["state"] != "not_applicable":
                    with self.subTest(extractor=name, capability=capability):
                        self.assertEqual((cell["state"], cell["code"]), ("unsupported", code))
        # Byte-level detection and retention need no runtime, so their fixtures still qualify them.
        self.assertEqual(by_name["image-ocr"]["capabilities"]["detect"]["state"], "qualified")
        self.assertEqual(by_name["converter-office-legacy"]["capabilities"]["retain"]["state"], "qualified")


@unittest.skipUnless(coverage.PROBES["docling"](ROOT)["available"], "pinned Docling runtime not provisioned")
class DoclingFixtureTests(unittest.TestCase):
    def test_every_pdf_and_image_capability_qualifies_with_the_pinned_runtime(self):
        report = coverage.evaluate(ROOT, registry=[e for e in coverage.REGISTRY if e.runtime == "docling"])
        for item in report["extractors"]:
            for capability, cell in item["capabilities"].items():
                with self.subTest(extractor=item["extractor"], capability=capability):
                    self.assertIn(cell["state"], {"qualified", "not_applicable"}, cell)


@unittest.skipUnless(coverage.PROBES["libreoffice"](ROOT)["available"], "LibreOffice runtime not provisioned")
class LibreOfficeFixtureTests(unittest.TestCase):
    def test_every_legacy_office_capability_qualifies_with_the_sandboxed_runtime(self):
        report = coverage.evaluate(ROOT, registry=[e for e in coverage.REGISTRY if e.runtime == "libreoffice"])
        for item in report["extractors"]:
            for capability, cell in item["capabilities"].items():
                with self.subTest(extractor=item["extractor"], capability=capability):
                    self.assertIn(cell["state"], {"qualified", "not_applicable"}, cell)


class InstancePolicyTests(unittest.TestCase):
    def test_a_retention_fixture_refused_by_the_evaluated_instances_policy_is_unqualified(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config").mkdir()
            policy = json.loads((ROOT / "config/policy.json").read_text())
            policy["excluded_name_patterns"] = [r"^sample\."]
            (root / "config/policy.json").write_text(json.dumps(policy))
            registry = [e for e in coverage.REGISTRY if e.extractor == "text-reader"]
            report = coverage.evaluate(root, registry=registry)
        cells = report["extractors"][0]["capabilities"]
        self.assertEqual(cells["retain"]["state"], "unqualified")
        self.assertEqual(cells["retain"]["code"], "fixture-failed")
        self.assertIn("excluded_path", cells["retain"]["detail"])

    def test_the_default_policy_still_qualifies_retention(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = [e for e in coverage.REGISTRY if e.extractor == "text-reader"]
            report = coverage.evaluate(Path(directory), registry=registry)
        self.assertEqual(report["extractors"][0]["capabilities"]["retain"]["state"], "qualified")


class DocsAndCliTests(unittest.TestCase):
    def test_the_checked_in_table_is_the_generated_table(self):
        self.assertEqual(coverage.main(["docs", "--check"]), 0)

    def test_a_stale_table_fails_the_check(self):
        with tempfile.TemporaryDirectory() as directory:
            page = Path(directory) / "page.md"
            text = coverage.DOCUMENT.read_text()
            page.write_text(text.replace("| `docx` |", "| `docx-edited` |", 1))
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(coverage.main(["docs", "--check", "--path", str(page)]), 1)
            self.assertIn("docs --write", err.getvalue())

    def test_write_regenerates_only_the_marked_block(self):
        with tempfile.TemporaryDirectory() as directory:
            page = Path(directory) / "page.md"
            page.write_text("intro\n" + coverage.BEGIN + "\nold\n" + coverage.END + "\noutro\n")
            self.assertEqual(coverage.main(["docs", "--write", "--path", str(page)]), 0)
            text = page.read_text()
            self.assertTrue(text.startswith("intro\n") and text.endswith("outro\n"))
            self.assertNotIn("old", text)
            self.assertEqual(coverage.main(["docs", "--check", "--path", str(page)]), 0)

    def test_the_generated_table_is_host_independent(self):
        table = coverage.table()
        self.assertNotIn(str(ROOT), table)
        self.assertEqual(table, coverage.table())

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = coverage.main(list(argv))
        return code, json.loads(out.getvalue())

    def test_report_prints_the_matrix_as_json(self):
        code, report = self.run_cli("report", "--skip-slow", "--root", str(ROOT))
        self.assertEqual(code, 0)
        self.assertEqual(report["schema"], coverage.SCHEMA)
        self.assertGreater(report["summary"]["qualified"], 0)

    def test_strict_fails_when_a_capability_is_unqualified(self):
        probe, _ = fixture("widget-text-1")
        registry = [entry(text=None)]
        with mock.patch.object(coverage, "REGISTRY", registry):
            code, report = self.run_cli("report", "--strict")
        self.assertEqual((code, report["summary"]["unqualified"]), (1, 1))
        with mock.patch.object(coverage, "REGISTRY", [entry(text=probe)]):
            code, _ = self.run_cli("report", "--strict")
        self.assertEqual(code, 0)

    def test_require_runtime_fails_when_that_runtime_is_unsupported(self):
        probe, _ = fixture("widget-text-1")
        registry = [entry(runtime="widget", text=probe)]
        with mock.patch.object(coverage, "REGISTRY", registry), \
                mock.patch.dict(coverage.PROBES, {"widget": missing}):
            code, _ = self.run_cli("report", "--require-runtime", "widget")
        self.assertEqual(code, 1)
        with mock.patch.object(coverage, "REGISTRY", registry), \
                mock.patch.dict(coverage.PROBES, {"widget": available}):
            code, _ = self.run_cli("report", "--require-runtime", "widget")
        self.assertEqual(code, 0)

    def test_the_preflight_check_is_informational_and_runs_no_fixture(self):
        from types import SimpleNamespace
        from the_librarian_mcp import preflight
        config = SimpleNamespace(root=ROOT, toolkit_root=ROOT, timeout_seconds=60)
        check = preflight.format_coverage(config)
        self.assertTrue(check["ok"], check)
        self.assertEqual(check["result"]["summary"]["qualified"], 0)
        self.assertIn("unsupported", check)
        self.assertTrue(check["action"])

    def test_status_summarizes_without_running_slow_fixtures_and_lists_gaps(self):
        code, status = self.run_cli("status", "--root", str(ROOT))
        self.assertEqual(code, 0)
        self.assertEqual(set(status), {"schema", "summary", "unsupported", "unqualified", "action"})
        self.assertTrue(all({"format", "extractor", "capability", "code"} <= set(row)
                            for row in status["unsupported"] + status["unqualified"]))


if __name__ == "__main__":
    unittest.main()
