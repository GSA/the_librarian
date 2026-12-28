"""The ``docbank`` Extractor backend (Kata 40v7).

``DocbankExtractorContract`` runs the shared ``ExtractorContract`` against a scratch API-only daemon with the same
local readers the built-in ``local-text`` profile uses. Each of the twelve formats is either claimed (and so
exercised by its fixture) or skipped with the docbank coverage state that explains it (``DaemonCoverage``); a
second run (``layout = "local"``) keeps PDF and image with the local Docling worker behind the same port. The
specifics cover the warning mapping, the consent and eligibility refusals and the configuration, with a canned
daemon where the real one cannot produce the case (OCR). Skipped with a reason when no docbank binary is available.
Every byte is synthetic."""
import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import io
import tempfile
import unittest
from unittest import mock
import zipfile

from tests import docbank_daemon, pdf_fixtures
from tests.substrate_contract import ExtractorContract, Fixture
from tests.test_convert import RTF, docx, fake_soffice, pptx, vsdx, xlsx
from tests.test_mhtml import html_part, image_part, message
from tests.test_substrate_local_extractor import GEMINI, image_attempt, odt, pages_unit
from tools.extraction import office_runtime, pdf_image, pdf_pages
from tools.substrate import docbank_client, docbank_extractor, registry
from tools.substrate.docbank_extractor import DocbankExtractor
from tools.substrate.errors import DocumentStoreFailure, ExtractionFailure
from tools.substrate.ports import Extractor
from tools.substrate.values import Version

JSON = {"Content-Type": "application/json"}
TWO_PAGES = pdf_fixtures.text_pdf(["Synthetic page one", "Synthetic page two"])
HTML = ("<html><body><h1>Widget Handbook</h1><p>Alpha beta gamma.</p><table><tr><th>Field</th><th>Rule</th></tr>"
        "<tr><td>Code</td><td>Required</td></tr></table><ul><li>First</li><li>Second</li></ul></body></html>")
TWELVE = ("text", "gemini-txt", "mhtml", "odt", "docx", "xlsx", "pptx", "vsdx", "rtf", "office-legacy", "pdf", "image")


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


OFFICE_MAIN = {"docx": ("word/document.xml", "wordprocessingml.document"), "xlsx": ("xl/workbook.xml", "spreadsheetml.sheet"),
               "pptx": ("ppt/presentation.xml", "presentationml.presentation")}


def office(format, raw):
    """A ``tests.test_convert`` synthetic package as a well-formed OPC package: docbank's reader detects the format
    from the declared main content type and the relationship types, which the converter fixtures leave generic."""
    part, kind = OFFICE_MAIN[format]
    types = ('<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/%s" '
             'ContentType="application/vnd.openxmlformats-officedocument.%s.main+xml"/></Types>' % (part, kind))
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as source, zipfile.ZipFile(out, "w") as target:
        for entry in source.infolist():
            data = source.read(entry)
            if entry.filename == "[Content_Types].xml":
                data = types.encode()
            elif entry.filename.endswith(".rels"):
                data = data.replace(b"http://x/", b"http://schemas.openxmlformats.org/officeDocument/2006/relationships/")
            target.writestr(entry, data)
    return out.getvalue()


def fixtures(claimed, *, scanned):
    """The synthetic input of every format in ``claimed``. ``scanned`` (the local Docling worker behind the port) gives
    PDF and image the page and OCR stand-ins of the local contract; otherwise a PDF is a text-layer PDF, which is all a
    docbank daemon reads."""
    converted = ("converted-format",)
    pdf = (Fixture("pdf", "plan.pdf", pdf_fixtures.text_pdf(["Synthetic page"]), "Scanned words of page 2",
                   reasons=("converted-format", "machine-ocr"), pages=(1, 2)) if scanned else
           Fixture("pdf", "plan.pdf", TWO_PAGES, "Synthetic page two", reasons=converted, pages=(1, 2),
                   refused=(b"not a pdf at all", "bad.pdf", "malformed-input")))
    every = [
        Fixture("text", "notes.md", b"Widget codes have four characters.\r\nSecond line", "Widget codes"),
        Fixture("gemini-txt", "Sync - Notes by Gemini.txt", GEMINI, "Alex: hello there"),
        Fixture("mhtml", "export.doc", message(html_part(HTML), image_part()), "Widget Handbook",
                refused=(b"MIME-Version: 1.0\r\nContent-Type: text/plain\r\n\r\nx", "export.mht", "malformed-input")),
        Fixture("odt", "plan.odt", odt(), "Plan overview"),
        Fixture("docx", "plan.docx", office("docx", docx()), "Plan overview", reasons=converted,
                refused=(b"not an office package", "bad.docx", "malformed-input")),
        Fixture("xlsx", "book.xlsx", office("xlsx", xlsx()), "Rent", reasons=converted),
        Fixture("pptx", "deck.pptx", office("pptx", pptx()), "First title", reasons=converted),
        Fixture("vsdx", "flow.vsdx", vsdx(), "\n", reasons=converted),
        Fixture("rtf", "memo.rtf", RTF, "\n", reasons=converted),
        Fixture("office-legacy", "old.doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 64, "Plan overview", reasons=converted),
        pdf,
        Fixture("image", "scan.png", pdf_fixtures.png(), "Scanned words on the page", reasons=("machine-ocr",), pages=(1,)),
    ]
    return [fixture for fixture in every if fixture.format in claimed]


@unittest.skipUnless(docbank_daemon.binary(), docbank_daemon.SKIP)
class DaemonCase(unittest.TestCase):
    """One scratch daemon (the readers of the built-in ``local-text`` profile as a plain rendition profile) per class,
    its consent granted once, as an operator would."""
    consent = True

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.daemon = docbank_daemon.Daemon(extra_config=docbank_daemon.RENDITION_CONFIG)
        cls.addClassCleanup(cls.daemon.stop)
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.root = Path(cls.directory.name) / "instance"
        cls.root.mkdir()
        cls.store = registry.document_store("docbank", url=cls.daemon.url, api_key=cls.daemon.key)
        cls.client = cls.store.client
        if cls.consent:
            cls.grant_consent()

    @classmethod
    def retain(cls, content, name):
        return cls.store.put(content, expected_sha256=sha(content), provenance={
            "origin_key": "receipt:" + sha(content)[:24], "name": name or "unnamed"})

    @classmethod
    def grant_consent(cls):
        version = cls.retain(b"Synthetic consent document\n", "consent.pdf")
        selector = {"node_id": int(version.document_id), "content_version_id": version.version_id,
                    "profile": docbank_daemon.RENDITION_PROFILE}
        plan = cls.client.call("POST", "/api/v1/processing/plans", headers=JSON, body=json.dumps({"selector": selector}).encode())
        cls.client.call("POST", "/api/v1/processing/consent/grants", headers=JSON, body=json.dumps({
            "selector": selector, "plan_fingerprint": plan.json()["fingerprint"]}).encode())

    def extractor(self, **options):
        return registry.extractor("docbank", root=self.root, url=self.daemon.url, api_key=self.daemon.key,
                                  profile=docbank_daemon.RENDITION_PROFILE, **options)

    def profile_fingerprint(self):
        profiles = self.client.call("GET", "/api/v1/processing/profiles").json()
        return next(p["fingerprint"] for p in profiles if p["name"] == docbank_daemon.RENDITION_PROFILE)


class DocbankExtractorContract(ExtractorContract, DaemonCase):
    """The formats a docbank daemon reads: the shared contract against the real daemon."""
    layout = "docbank"

    def make_backend(self):
        return self.extractor(layout=self.layout)

    def fixtures(self):
        return fixtures(set(self.make_backend().capabilities()), scanned=self.layout == "local")

    def version(self, content, name=""):
        return self.retain(content, name)

    def expected_engine(self, format):
        return self.profile_fingerprint()

    def test_every_format_is_claimed_or_skipped_for_a_coverage_state(self):
        snapshot = self.client.call("GET", "/api/v1/formats/capabilities").json()
        states = {row["id"]: row["capabilities"]["text"]["state"] for row in snapshot["formats"]}
        for format in TWELVE:
            with self.subTest(format=format):
                code = self.backend.available(format)
                if self.backend._delegated(format):  # the local Docling worker's own availability
                    self.assertEqual(code, self.backend.local.available(format))
                elif format in self.backend.capabilities():
                    self.assertIsNone(code)
                else:
                    state = states.get(docbank_extractor.CATALOG[format], "unknown")
                    self.assertEqual(code, "docbank-text-" + state.replace("_", "-"))
                    self.assertNotEqual(state, "qualified")

    def test_the_daemon_claims_what_its_coverage_snapshot_qualifies(self):
        self.assertEqual(set(self.backend.capabilities()), {"mhtml", "pdf", "docx", "xlsx", "pptx"})
        self.assertEqual(self.backend.capabilities()["pdf"], {"retain", "text", "pages"})
        self.assertEqual(self.backend.capabilities()["docx"], {"retain", "text"})

    def test_a_format_that_is_not_claimed_is_refused_with_its_coverage_state(self):
        content = odt()
        with self.assertRaises(ExtractionFailure) as raised:
            self.backend.extract(self.version(content, "plan.odt"), content, format="odt", name="plan.odt")
        self.assertEqual(raised.exception.code, "docbank-text-unsupported")


class DocbankLocalLayoutContract(DocbankExtractorContract):
    """``layout = "local"``: PDF and image stay with the local Docling worker behind the same port."""
    layout = "local"

    def using_fixtures(self):
        stack = contextlib.ExitStack()
        tools = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        fake_soffice(tools, docx())
        stack.enter_context(mock.patch.dict(os.environ, {office_runtime.RUNTIME_ENV: str(tools / "soffice"),
                                                         office_runtime.SANDBOX_ENV: "none"}))
        office_runtime.reset()
        stack.callback(office_runtime.reset)
        stack.enter_context(mock.patch.object(pdf_pages, "_run", pages_unit))
        stack.enter_context(mock.patch.object(pdf_image, "_attempt", image_attempt))
        return stack

    def expected_engine(self, format):
        if format == "pdf":
            return pdf_pages.extractor(self.root)["sha256"]
        if format == "image":
            return pdf_image.extractor(self.root)["sha256"]
        return self.profile_fingerprint()

    def test_the_daemon_claims_what_its_coverage_snapshot_qualifies(self):
        self.assertEqual(set(self.backend.capabilities()), {"mhtml", "pdf", "image", "docx", "xlsx", "pptx"})
        self.assertEqual(self.backend.capabilities()["image"], {"detect", "retain", "text", "pages"})

    def test_a_format_that_is_not_claimed_is_refused_with_its_coverage_state(self):
        super().test_a_format_that_is_not_claimed_is_refused_with_its_coverage_state()


class MediaTypes(DaemonCase):
    """docbank's plan refuses a generic upload, so the document store names the type a file's extension implies."""
    consent = False

    def media_type(self, content, name):
        version = self.retain(content, name)
        return self.client.call("GET", f"/api/v1/versions/{version.version_id}").json()["mime_type"]

    def test_a_file_is_stored_under_the_media_type_its_name_implies(self):
        self.assertEqual(self.media_type(b"Synthetic notes\n", "notes.md"), "text/markdown")
        self.assertEqual(self.media_type(TWO_PAGES, "plan.pdf"), "application/pdf")
        self.assertEqual(self.media_type(message(html_part(HTML), image_part()), "export.doc"), "multipart/related")
        self.assertEqual(self.media_type(b"\x01\x02 synthetic", "blob.bin"), "application/octet-stream")

    def test_structured_text_is_stored_under_its_real_type_and_a_plan_accepts_it(self):
        for name, content, expected in (("data.json", b'{"synthetic": 1}\n', "application/json"),
                                        ("table.csv", b"a,b\n1,2\n", "text/csv"), ("config.yaml", b"k: v\n", "application/yaml")):
            version = self.retain(content, name)
            self.assertEqual(self.client.call("GET", f"/api/v1/versions/{version.version_id}").json()["mime_type"], expected)
            selector = {"node_id": int(version.document_id), "content_version_id": version.version_id,
                        "profile": docbank_daemon.RENDITION_PROFILE}
            plan = self.client.call("POST", "/api/v1/processing/plans", headers=JSON, body=json.dumps({"selector": selector}).encode())
            self.assertFalse(plan.json().get("rendition_ineligible_reason"), name)


class Canned:
    """A daemon that answers each request from a table; ``calls`` records ``(method, path)``."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def send(self, method, path, **options):
        self.calls.append((method, path))
        answer = self.answers[(method, path)]
        status, headers, body = answer() if callable(answer) else answer  # a callable answers differently each time
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        return docbank_client.Response(status, headers, body, {})


def coverage(**states):
    return {"contract_version": "format-coverage/v1", "formats": [
        {"id": catalog, "extensions": [catalog], "capabilities": {"text": {"state": state}}}
        for catalog, state in states.items()]}


def markdown(text, *, source, warnings="", completeness="complete", pages=()):
    """A docbank sanitized-Markdown rendition as the daemon returns it: ``(headers, bytes)``."""
    body = text.encode()
    entries = "".join(f"      - key: \"k\"\n        kind: \"page\"\n        page: {n}\n" for n in pages)
    front = ("---\ndocbank:\n  contract: \"docbank-sanitized-markdown/v1\"\n  source:\n"
             f"    sha256: \"{source}\"\n  rendition:\n    body_sha256: \"{sha(body)}\"\n"
             f"    completeness: \"{completeness}\"\n  document:\n    unit_kind: \"page\"\n"
             f"  navigation:\n    entries:\n{entries}---\n").encode()
    raw = front + body
    return raw, {"X-Docbank-Blob-Hash": sha(raw), "X-Docbank-Blob-Size": str(len(raw)),
                 "X-Docbank-Rendition-Warnings": warnings, "X-Docbank-Rendition-Completeness": completeness}


class MappingTests(unittest.TestCase):
    """The warning-to-reason mapping, the claims and the refusals, against a canned daemon (OCR needs a runtime the
    scratch daemon does not have)."""
    CONTENT = b"synthetic source\n"
    VERSION = Version("00000000-0000-4000-8000-000000000001", "7", sha(CONTENT), len(CONTENT))
    SELECT = ("POST", "/api/v1/renditions/select")

    def backend(self, answers, **states):
        answers = {("GET", "/api/v1/formats/capabilities"): (200, {}, coverage(**(states or {"pdf": "qualified"}))),
                   ("GET", "/api/v1/processing/profiles"): (200, {}, [{"name": "p", "fingerprint": "f" * 64}]), **answers}
        return DocbankExtractor(Canned(answers), profile="p")

    def rendition(self, format="pdf", **options):  # a pdf-qualified daemon
        raw, headers = markdown("Synthetic text\n", source=self.VERSION.sha256, **options)
        headers["X-Docbank-Content-Version"] = self.VERSION.version_id
        backend = self.backend({self.SELECT: (200, headers, raw)})
        original = backend.client.send

        def send(method, path, **kw):
            response = original(method, path, **kw)
            response.trailers = {"content-digest": "sha-256=:" + base64.b64encode(
                hashlib.sha256(response.body).digest()).decode() + ":"}
            return response
        backend.client.send = send
        return backend, backend.extract(self.VERSION, self.CONTENT, format=format, name="a.pdf")

    def test_a_non_ascii_title_in_the_envelope_does_not_shift_the_body(self):
        raw, headers = markdown("Synthetic text\n", source=self.VERSION.sha256)
        raw = raw.replace(b"unit_kind:", "title: \"Résumé — überblick\"\n    unit_kind:".encode(), 1)
        headers["X-Docbank-Blob-Hash"], headers["X-Docbank-Blob-Size"] = sha(raw), str(len(raw))
        headers["X-Docbank-Content-Version"] = self.VERSION.version_id
        backend = self.backend({self.SELECT: (200, headers, raw)})
        original = backend.client.send

        def send(method, path, **kw):
            response = original(method, path, **kw)
            response.trailers = {"content-digest": "sha-256=:" + base64.b64encode(
                hashlib.sha256(response.body).digest()).decode() + ":"}
            return response
        backend.client.send = send
        self.assertEqual(backend.extract(self.VERSION, self.CONTENT, format="pdf", name="a.pdf").payload["markdown"], "Synthetic text\n")

    def test_docbank_warnings_become_librarian_confidence_reasons(self):
        for warnings, completeness, expected in (
                ("", "complete", ("converted-format",)),
                ("converted_format", "complete", ("converted-format",)),
                ("converted_format,machine_ocr", "complete", ("converted-format", "machine-ocr")),
                ("machine_ocr,partial_ocr_failure", "partial", ("converted-format", "machine-ocr", "incomplete-rendition")),
                ("degraded_provenance,external_references_blocked", "complete", ("converted-format",)),
                ("", "partial", ("converted-format", "incomplete-rendition"))):
            with self.subTest(warnings=warnings, completeness=completeness):
                self.assertEqual(self.rendition(warnings=warnings, completeness=completeness)[1].confidence_reasons, expected)

    def test_a_format_docbank_reads_without_conversion_has_no_reason_of_its_own(self):
        raw, headers = markdown("Synthetic text\n", source=self.VERSION.sha256)
        headers["X-Docbank-Content-Version"] = self.VERSION.version_id
        backend = self.backend({self.SELECT: (200, headers, raw)}, mhtml="qualified")
        original = backend.client.send
        backend.client.send = lambda *a, **k: setattr(r := original(*a, **k), "trailers", {
            "content-digest": "sha-256=:" + base64.b64encode(hashlib.sha256(r.body).digest()).decode() + ":"}) or r
        rendition = backend.extract(self.VERSION, self.CONTENT, format="mhtml", name="a.mhtml")
        self.assertEqual(rendition.confidence_reasons, ())

    def test_the_engine_is_the_daemons_profile_fingerprint_and_follows_it(self):
        backend, rendition = self.rendition()
        self.assertEqual(rendition.engine, "f" * 64)
        backend._fingerprint = None
        backend.client.answers[("GET", "/api/v1/processing/profiles")] = (200, {}, [{"name": "p", "fingerprint": "e" * 64}])
        self.assertEqual(backend.engine("pdf"), "e" * 64)

    def test_only_a_qualified_text_state_is_claimed_and_every_other_state_is_the_reason(self):
        backend = self.backend({}, pdf="qualified", mhtml="unqualified", odt="unsupported", docx="not_applicable")
        self.assertEqual(set(backend.capabilities()), {"pdf"})
        self.assertEqual([backend.available(f) for f in ("pdf", "mhtml", "odt", "docx", "rtf")],
                         [None, "docbank-text-unqualified", "docbank-text-unsupported", "docbank-text-not-applicable",
                          "docbank-text-unknown"])

    def test_an_unlisted_profile_is_unavailable_and_claims_nothing(self):
        backend = self.backend({("GET", "/api/v1/processing/profiles"): (200, {}, [])})
        self.assertEqual(backend.capabilities(), {})
        self.assertEqual(backend.available("pdf"), "docbank-profile-unavailable")
        with self.assertRaises(ExtractionFailure) as raised:
            backend.engine("pdf")
        self.assertEqual(raised.exception.code, "docbank-profile-unavailable")

    def test_a_daemon_without_the_coverage_endpoint_or_contract_must_be_upgraded(self):
        for answer in ((404, {}, b""), (200, {}, {"contract_version": "format-coverage/v9", "formats": []})):
            with self.subTest(status=answer[0]), self.assertRaises(ExtractionFailure) as raised:
                self.backend({("GET", "/api/v1/formats/capabilities"): answer}).capabilities()
            self.assertEqual(raised.exception.code, "daemon-upgrade-required")

    def test_a_rendition_whose_bytes_do_not_match_their_digest_is_never_read(self):
        raw, headers = markdown("Synthetic text\n", source=self.VERSION.sha256)
        headers["X-Docbank-Content-Version"] = self.VERSION.version_id
        backend = self.backend({self.SELECT: (200, headers, raw[:-3] + b"xyz")})
        with self.assertRaises(ExtractionFailure) as raised:
            backend.extract(self.VERSION, self.CONTENT, format="pdf", name="a.pdf")
        self.assertEqual(raised.exception.code, "integrity-mismatch")

    def test_a_rendition_of_other_bytes_than_the_retained_version_is_refused(self):
        raw, headers = markdown("Synthetic text\n", source="0" * 64)
        headers["X-Docbank-Content-Version"] = self.VERSION.version_id
        backend = self.backend({self.SELECT: (200, headers, raw)})
        original = backend.client.send
        backend.client.send = lambda *a, **k: setattr(r := original(*a, **k), "trailers", {
            "content-digest": "sha-256=:" + base64.b64encode(hashlib.sha256(r.body).digest()).decode() + ":"}) or r
        with self.assertRaises(ExtractionFailure) as raised:
            backend.extract(self.VERSION, self.CONTENT, format="pdf", name="a.pdf")
        self.assertEqual(raised.exception.code, "version-mismatch")

    def test_a_consented_profile_whose_flow_leaves_the_machine_is_run(self):
        raw, headers = markdown("Synthetic text\n", source=self.VERSION.sha256)
        headers["X-Docbank-Content-Version"] = self.VERSION.version_id
        plan = {"fingerprint": "a" * 64, "consent_required": False, "flow": [{"trust_boundary": "operator_network"}]}
        job = {"type": "status", "terminal": True, "status": {"state": "completed"}}
        backend = self.backend({("POST", "/api/v1/processing/plans"): (200, {}, plan),
                                ("POST", "/api/v1/processing/jobs"): (200, {}, job)})
        selects = iter([(404, {}, b"{}"), (200, headers, raw)])
        backend.client.answers[self.SELECT] = lambda: next(selects)
        original = backend.client.send
        backend.client.send = lambda *a, **k: setattr(r := original(*a, **k), "trailers", {
            "content-digest": "sha-256=:" + base64.b64encode(hashlib.sha256(r.body).digest()).decode() + ":"}) or r
        rendition = backend.extract(self.VERSION, self.CONTENT, format="pdf", name="a.pdf")
        self.assertEqual(rendition.payload["markdown"], "Synthetic text\n")
        self.assertIn(("POST", "/api/v1/processing/jobs"), backend.client.calls)

    def test_a_profile_needing_consent_is_refused_whatever_its_trust_boundary(self):
        for boundary in ("local_process", "operator_network", "hosted_provider"):
            with self.subTest(boundary=boundary):
                plan = {"fingerprint": "a" * 64, "consent_required": True, "flow": [{"trust_boundary": boundary}]}
                backend = self.backend({self.SELECT: (404, {}, b"{}"), ("POST", "/api/v1/processing/plans"): (200, {}, plan)})
                with self.assertRaises(ExtractionFailure) as raised:
                    backend.extract(self.VERSION, self.CONTENT, format="pdf", name="a.pdf")
                self.assertEqual(raised.exception.code, "consent-required")
                self.assertNotIn(("POST", "/api/v1/processing/jobs"), backend.client.calls)

    def test_a_profile_without_consent_is_refused_and_no_consent_is_granted(self):
        plan = {"fingerprint": "a" * 64, "consent_required": True, "flow": [{"trust_boundary": "local_process"}]}
        backend = self.backend({self.SELECT: (404, {}, b"{}"), ("POST", "/api/v1/processing/plans"): (200, {}, plan)})
        with self.assertRaises(ExtractionFailure) as raised:
            backend.extract(self.VERSION, self.CONTENT, format="pdf", name="a.pdf")
        self.assertEqual(raised.exception.code, "consent-required")
        self.assertFalse([c for c in backend.client.calls if "consent" in c[1] or "jobs" in c[1]])

    def test_a_source_the_daemon_will_not_read_keeps_its_reason(self):
        plan = {"fingerprint": "a" * 64, "rendition_ineligible_reason": "unsupported_media_type", "flow": []}
        backend = self.backend({self.SELECT: (404, {}, b"{}"), ("POST", "/api/v1/processing/plans"): (200, {}, plan)})
        with self.assertRaises(ExtractionFailure) as raised:
            backend.extract(self.VERSION, self.CONTENT, format="pdf", name="a.pdf")
        self.assertEqual(raised.exception.code, "unsupported-media-type")

    def test_an_unreachable_daemon_is_a_coded_extraction_failure(self):
        client = docbank_client.Client("http://127.0.0.1:9", "k" * 16, timeout=2)
        with self.assertRaises(ExtractionFailure) as raised:
            DocbankExtractor(client, profile="p").capabilities()
        self.assertEqual(raised.exception.code, "backend-unavailable")


class ConfigTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "config").mkdir()

    def write(self, **fields):
        path = self.root / docbank_client.CONFIG_FILE
        path.write_text(json.dumps(fields))
        return path

    def test_the_instance_file_names_the_daemon_profile_and_layout(self):
        self.write(url="http://127.0.0.1:1", extraction_profile="p", extraction_layout="local")
        backend = registry.extractor("docbank", root=self.root, api_key="k" * 16)
        self.assertEqual((backend.profile, backend.local is not None), ("p", True))
        self.assertIsInstance(backend, Extractor)

    def test_an_extractor_without_a_profile_or_with_an_unknown_layout_is_a_configuration_error(self):
        self.write(url="http://127.0.0.1:1")
        for options in ({}, {"profile": "p", "layout": "elsewhere"}, {"profile": "Not A Name"}):
            with self.subTest(options=options), self.assertRaises(ExtractionFailure) as raised:
                registry.extractor("docbank", root=self.root, api_key="k" * 16, **options)
            self.assertEqual(raised.exception.code, "backend-config")

    def test_a_remote_plain_http_daemon_is_refused_before_any_request(self):
        with self.assertRaises(ExtractionFailure) as raised:
            registry.extractor("docbank", url="http://daemon.example.invalid", api_key="k" * 16, profile="p")
        self.assertEqual(raised.exception.code, "backend-config")

    def test_an_unreadable_key_or_instance_file_is_an_extraction_failure_and_a_store_failure_for_the_store(self):
        self.write(url="http://127.0.0.1:1", api_key_file="missing.key")
        with self.assertRaises(ExtractionFailure):
            registry.extractor("docbank", root=self.root, profile="p")
        with self.assertRaises(DocumentStoreFailure):
            registry.document_store("docbank", root=self.root)
        (self.root / docbank_client.CONFIG_FILE).write_text("{")
        with self.assertRaises(ExtractionFailure):
            registry.extractor("docbank", root=self.root, profile="p")

    def test_the_local_backend_stays_the_default(self):
        self.assertEqual(registry.extractor().name, "local")


class LocalAdapter(unittest.TestCase):
    def test_the_catalog_lifecycle_is_the_local_adapters_and_not_the_ports(self):
        local = registry.local_extraction()
        for name in ("payload", "lifecycle", "reader_version"):
            self.assertTrue(callable(getattr(local, name)))
            self.assertFalse(hasattr(DocbankExtractor, name))


if __name__ == "__main__":
    unittest.main()
