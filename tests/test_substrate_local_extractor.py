"""The ``local`` Extractor backend passes the shared contract on synthetic fixtures for every format it claims,
and intake reaches the readers through the port (Kata haa0)."""
import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from zipfile import ZipFile

from tests import pdf_fixtures
from tests.substrate_contract import ExtractorContract, Fixture
from tests.test_convert import RTF, docx, fake_soffice, pptx, vsdx, xlsx
from tests.test_mhtml import html_part, image_part, message
from tools.extraction import convert, extract, office_runtime, pdf_image, pdf_pages
from tools.intake import adapters, cohort_ingest, docsync
from tools.substrate import registry
from tools.substrate.errors import ExtractionFailure
from tools.substrate.local_extractor import CAPABILITIES, LocalExtractor
from tools.substrate.ports import CAPABILITIES as PORT_CAPABILITIES, Extractor
from tools.substrate.values import Rendition

GEMINI = b"Summary\nDecided things.\nTranscript\nAlex: hello there\n"
DC = "http://purl.org/dc/elements/1.1/"
OFFICE, TEXT = extract.NS["office"], extract.NS["text"]
SCAN = {"page": 2, "text": "", "image_objects": 1, "width": 612.0, "height": 792.0}
LAYER = {"page": 1, "text": "\n".join("The quick brown fox jumps over the lazy dog number %d." % i for i in range(6)),
         "image_objects": 0, "width": 612.0, "height": 792.0}


def odt(title="Synthetic plan"):
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as z:
        z.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        z.writestr("content.xml", '<office:document-content xmlns:office="%s" xmlns:text="%s"><office:body>'
                   "<office:text><text:p>Plan overview</text:p></office:text></office:body>"
                   "</office:document-content>" % (OFFICE, TEXT))
        z.writestr("meta.xml", '<office:document-meta xmlns:office="%s" xmlns:dc="%s"><office:meta>'
                   "<dc:title>%s</dc:title></office:meta></office:document-meta>" % (OFFICE, DC, title))
        z.writestr("META-INF/manifest.xml", "<manifest/>")
    return buffer.getvalue()


def ocr_report():
    document = {"body": {"children": [{"$ref": "#/texts/0"}]}, "furniture": {"children": []},
                "texts": [{"text": "Scanned words on the page", "prov": [{"page_no": 1}]}]}
    return {"conversion": {"document": document, "pages": [{"page_no": 1, "textless": False}],
                           "confidence": {"mean_grade": "good"}, "warnings": []},
            "runtime": {"python": "test"}, "profile": {"version": "test"}, "assets": {}}


def pages_unit(directory, job, wall_seconds, limits, log=None):
    """Stands in for the Docling page unit: page 1 has a text layer, page 2 is a scan read by OCR."""
    if job["kind"] == "inventory":
        return {"reader": "pypdfium2", "version": "test", "page_count": 2, "pages": [LAYER, SCAN]}, 1
    return {"texts": ["Scanned words of page %d" % job["page"]], "textless": False,
            "confidence": {"mean_grade": "good"}, "notes": [], "render": {"scale": 3.0},
            "method": {"kind": "docling-ocr"}}, 1


def image_attempt(raw, name, format_name, paths, work, limits):
    return pdf_image.ocr_payload(ocr_report(), "image"), {}


class LocalExtractorContract(ExtractorContract, unittest.TestCase):
    """Every format the backend claims, read by its real reader; only the pinned Docling runtime and
    LibreOffice are replaced by small stand-ins, so no model assets are needed."""

    def make_backend(self):
        self.root = self.workspace() / "instance"
        self.root.mkdir()
        return registry.extractor("local", root=self.root)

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

    def fixtures(self):
        converted = ("converted-format",)
        return [
            Fixture("text", "notes.md", b"Fund codes have four characters.\r\nSecond line", "Fund codes",
                    refused=(b"\xff\xfeA\x00", "notes.md", "extraction-refused")),
            Fixture("gemini-txt", "Sync - Notes by Gemini.txt", GEMINI, "Alex: hello there"),
            Fixture("mhtml", "export.doc", message(html_part(), image_part()), "Fund Code Maintenance"),
            Fixture("odt", "plan.odt", odt(), "Plan overview", metadata={"title": "Synthetic plan"},
                    refused=(b"not a package", "plan.odt", "extraction-refused")),
            Fixture("docx", "plan.docx", docx(), "Fund codes are four characters", reasons=converted,
                    refused=(b"PK\x03\x04 not a zip", "plan.docx", "container-invalid")),
            Fixture("xlsx", "book.xlsx", xlsx(), "| ", reasons=converted),
            Fixture("pptx", "deck.pptx", pptx(), "\n", reasons=converted),
            Fixture("vsdx", "flow.vsdx", vsdx(), "\n", reasons=converted),
            Fixture("rtf", "memo.rtf", RTF, "\n", reasons=converted),
            Fixture("office-legacy", "old.doc", convert.OLE + b"\0" * 64, "Fund codes are four characters",
                    reasons=converted),
            Fixture("pdf", "plan.pdf", pdf_fixtures.text_pdf(["Synthetic page"]),
                    "Scanned words of page 2", reasons=("converted-format", "machine-ocr"), pages=(1, 2)),
            Fixture("image", "scan.png", pdf_fixtures.png(), "Scanned words on the page",
                    reasons=("machine-ocr",), pages=(1,),
                    refused=(pdf_fixtures.png_header(20000, 20000), "big.png", "extract-pixel-limit")),
        ]

    def expected_engine(self, format):
        if format == "pdf":
            return pdf_pages.extractor(self.root)["sha256"]
        if format == "image":
            return pdf_image.extractor(self.root)["sha256"]
        if format in convert.FORMATS:
            return convert.fingerprint(self.root, format)
        return extract.fingerprint(self.root, format)

    def test_the_claims_cover_every_format_intake_reads(self):
        from tools.intake import upload
        self.assertEqual(set(CAPABILITIES), set(upload.FORMATS))


class LocalExtractorSpecifics(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "instance"
        self.root.mkdir()
        self.backend = registry.extractor("local", root=self.root)

    def test_the_local_backend_satisfies_the_extractor_port(self):
        self.assertIsInstance(self.backend, Extractor)
        self.assertEqual(self.backend.name, "local")
        self.assertTrue(all(c <= set(PORT_CAPABILITIES) for c in self.backend.capabilities().values()))

    def test_an_unknown_backend_name_is_refused(self):
        with self.assertRaises(ValueError):
            registry.extractor("not-a-backend")

    def test_detection_follows_content_then_suffix(self):
        found = lambda raw, name: (lambda d: (d.format, d.refusal))(self.backend.detect(raw, name=name))
        self.assertEqual(found(docx(), "x.doc"), ("docx", None))  # a Word package under the legacy suffix
        self.assertEqual(found(RTF, "x.rtf"), ("rtf", None))
        self.assertEqual(found(RTF, "x.doc"), ("text", None))  # strict text under a text suffix keeps the text reader
        self.assertEqual(found(message(html_part()), "page.txt"), ("mhtml", None))
        self.assertEqual(found(b"plain words", "notes"), ("text", None))
        self.assertEqual(found(b"\x00\x01\x02", "blob.bin"), (None, "binary-content"))
        self.assertEqual(found(b"PK\x03\x04 broken", "x.docx"), (None, "container-invalid"))
        self.assertEqual(found(b"{}", "data.json"), ("text", None))
        self.assertEqual(found(b"%PDF-1.4", "a.pdf"), ("pdf", None))
        self.assertEqual(found(b"not a pdf", "a.pdf"), (None, "type_mismatch"))
        self.assertEqual(found(pdf_fixtures.png_header(20000, 20000), "bomb.png"), ("image", "pixel-limit"))
        self.assertEqual(found(b"", "a.png"), (None, "unsupported_type"))

    def test_legacy_office_and_paged_formats_report_why_they_cannot_run(self):
        with mock.patch.object(office_runtime, "locate", return_value=None):
            self.assertEqual(self.backend.available("office-legacy"), "needs-converter-runtime")
        self.assertIsNone(self.backend.available("text"))
        self.assertEqual(self.backend.available("pdf"), pdf_image.NOT_PROVISIONED)
        self.assertEqual(LocalExtractor().available("pdf"), "root-required")

    def test_a_paged_format_needs_an_instance_root(self):
        content = pdf_fixtures.text_pdf(["x"])
        version = ExtractorContract.version(self, content)
        with self.assertRaises(ExtractionFailure) as raised:
            LocalExtractor().extract(version, content, format="pdf", name="a.pdf")
        self.assertEqual(raised.exception.code, "root-required")

    def test_an_oversized_source_is_refused_before_it_is_read(self):
        content = b"a" * (extract.MAX_SOURCE + 1)
        version = ExtractorContract.version(self, content)
        with self.assertRaises(ExtractionFailure) as raised:
            self.backend.extract(version, content, format="text", name="big.txt")
        self.assertEqual(raised.exception.code, "over-limit")

    def test_text_keeps_the_terminators_of_the_source_and_ocr_lines_are_separated(self):
        version = lambda raw: ExtractorContract.version(self, raw)
        for raw in (b"plain words", b"a\r\nb\rc\n", b"a\n\nb"):
            with self.subTest(raw=raw):
                rendition = self.backend.extract(version(raw), raw, format="text", name="a.txt")
                self.assertEqual(self.backend.text(rendition), raw.decode())
        ocr = pdf_image.ocr_payload({**ocr_report(), "conversion": {**ocr_report()["conversion"], "document": {
            "body": {"children": [{"$ref": "#/texts/0"}, {"$ref": "#/texts/1"}]}, "furniture": {"children": []},
            "texts": [{"text": "one", "prov": [{"page_no": 1}]}, {"text": "two", "prov": [{"page_no": 1}]}]}}}, "image")
        rendition = Rendition("v", "image", "e", "0" * 64, (), ocr)
        self.assertEqual(self.backend.text(rendition), "one\ntwo\n")

    def test_a_page_without_text_is_still_a_page_of_the_rendition(self):
        blank = {"conversion": {"document": {"body": {"children": []}, "furniture": {"children": []}},
                                "pages": [{"page_no": 1, "textless": True}], "confidence": {}, "warnings": []},
                 "runtime": {}, "profile": {"version": "t"}, "assets": {}}
        rendition = Rendition("v", "image", "e", "0" * 64, (), pdf_image.ocr_payload(blank, "image"))
        self.assertEqual((self.backend.text(rendition), self.backend.pages(rendition)), ("", (1,)))

    def test_a_refused_mime_document_has_the_same_code_in_detect_and_extract(self):
        raw = message(html_part(), image_part(), close=False).replace(b"text/html", b"text/plain")
        detected = self.backend.detect(raw, name="export.doc")
        self.assertIsNone(detected.format)
        self.assertTrue(detected.refusal)
        with self.assertRaises(ExtractionFailure) as raised:
            self.backend.extract(ExtractorContract.version(self, raw), raw, format="mhtml", name="export.doc")
        self.assertEqual(raised.exception.code, detected.refusal)

    def test_a_failure_keeps_its_code_across_a_process_boundary(self):
        import pickle
        error = pickle.loads(pickle.dumps(ExtractionFailure("extract-timeout", "slow")))
        self.assertEqual((error.code, str(error)), ("extract-timeout", "slow"))

    def test_the_text_family_payload_is_what_the_extractor_modules_return(self):
        for format, raw in (("text", b"a\nb\n"), ("gemini-txt", GEMINI), ("odt", odt())):
            with self.subTest(format=format):
                self.assertEqual(self.backend.payload(format, raw), extract.parse_payload(format, raw, self.root))


class IntakeReachesThePort(unittest.TestCase):
    def test_classification_asks_the_port_to_detect(self):
        with mock.patch.object(LocalExtractor, "detect", autospec=True, side_effect=LocalExtractor.detect) as spy:
            result = cohort_ingest._format(Path("notes.txt"), b"plain words", None)
        self.assertEqual(result, ("text", None))
        spy.assert_called_once()

    def test_the_parse_ahead_job_reads_through_the_port(self):
        with mock.patch.object(LocalExtractor, "payload", autospec=True, side_effect=LocalExtractor.payload) as spy:
            digest, payload = cohort_ingest.preparse("text", b"a\n", None)
        self.assertEqual((digest[:8], payload["format"]), ("87428fc5", "text"))
        spy.assert_called_once()

    def test_the_lifecycle_module_of_each_format_is_unchanged(self):
        expected = {"pdf": pdf_pages, "image": pdf_image, "docx": convert, "office-legacy": convert,
                    "rtf": convert, "text": extract, "gemini-txt": extract, "mhtml": extract, "odt": extract}
        for format, module in expected.items():
            with self.subTest(format=format):
                self.assertIs(adapters.extractor_for(format), module)
                self.assertIs(LocalExtractor.lifecycle(format), module)

    def test_reader_versions_keep_their_request_name_suffixes(self):
        self.assertEqual(docsync.suffix_of("text"), "")
        self.assertEqual(docsync.suffix_of("mhtml"), "-m%d" % __import__("tools.extraction.mhtml", fromlist=["x"]).METHOD_VERSION)
        self.assertEqual(docsync.suffix_of("docx"), convert.request_version("docx"))


if __name__ == "__main__":
    unittest.main()
