"""The ``local`` Extractor backend: the existing readers behind one port, unchanged (Kata haa0).

It routes each format to the code that already reads it and does not change what any of it does:

- text, Gemini transcripts, MIME HTML and ODT: ``tools.extraction.extract`` / ``mhtml`` (stdlib parsers);
- Office packages, RTF and legacy binary Office: ``tools.extraction.convert`` (stdlib worker; legacy files go
  through the sandboxed LibreOffice of ``office_runtime``);
- PDF (page by page, text layer with per-page OCR fallback) and images: ``tools.extraction.pdf_pages`` and
  ``pdf_image`` (the pinned offline Docling runtime).

``extract`` only reads bytes and returns a ``Rendition``; publishing it to the catalog stays in each module's
``prepare`` / ``register`` lifecycle, which ``lifecycle`` hands to the intake code that still needs it.
The engine identity of a rendition is the extractor hash those modules already pin in their envelopes.
"""
import hashlib
from pathlib import Path
import tempfile

from tools.extraction import bounded, convert, extract, mhtml, pdf_image, pdf_pages
from tools.substrate.errors import (EXTRACTION_REFUSED, ROOT_REQUIRED, UNSUPPORTED_FORMAT, VERSION_MISMATCH,
                                    ExtractionFailure)
from tools.substrate.values import Detection, Rendition

TEXT_FAMILY = ("text", "gemini-txt", "mhtml", "odt")
CONVERTED = tuple(convert.FORMATS)
PAGED = ("pdf", "image")
_BASIC = frozenset({"detect", "retain", "text"})
# Every capability below is exercised by a named fixture in tests/test_substrate_local_extractor.py.
CAPABILITIES = {
    **{name: _BASIC for name in ("text", "gemini-txt", "mhtml", *CONVERTED, "image")},
    "odt": _BASIC | {"metadata"},
    "pdf": _BASIC | {"pages"},
}
CAPABILITIES["image"] = CAPABILITIES["image"] | {"pages"}
PDF_SUFFIX, IMAGE_SUFFIXES = ".pdf", frozenset({".png", ".jpg", ".jpeg"})
PNG, JPEG = b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff"
SOURCE_LIMIT = convert.MAX_SOURCE


class LocalExtractor:
    name = "local"

    def __init__(self, root=None, settings=None):
        self.root = None if root is None else Path(root)
        self.settings = settings

    def capabilities(self):
        return dict(CAPABILITIES)

    # Availability and identity

    def available(self, format):
        self._claimed(format)
        if format == "office-legacy":
            return convert.runtime_refusal()
        if format in PAGED:
            if self.root is None:
                return ROOT_REQUIRED
            return None if pdf_image.provisioned(self.root) else pdf_image.NOT_PROVISIONED
        return None

    def engine(self, format):
        """The extractor hash the format's extraction envelope pins (``extractor.sha256``)."""
        self._claimed(format)
        try:
            if format in TEXT_FAMILY:
                return extract.fingerprint(self.root, format)
            if format in CONVERTED:
                return convert.fingerprint(self.root, format)
            return (pdf_pages if format == "pdf" else pdf_image).extractor(self._instance())["sha256"]
        except convert.ConversionError as error:
            raise ExtractionFailure(error.code, str(error)) from error

    # Detection

    def detect(self, content, *, name):
        """The format ``content`` is read as (content decides, within the suffixes a format plausibly carries).

        Mirrors cohort classification: PDFs and images by suffix and magic bytes (an image whose header declares
        more pixels than the cap is recognised but refused), then ODT by suffix, then Office/RTF containers,
        MIME HTML, Gemini transcripts and strict UTF-8 text.
        """
        suffix = Path(name).suffix.lower()
        if suffix == PDF_SUFFIX or suffix in IMAGE_SUFFIXES:
            return self._paged(content, suffix)
        if suffix == ".odt":
            return Detection("odt")
        if suffix not in extract.TEXT_SUFFIXES or convert.text_refusal(content) is not None:
            found, code = convert.admission(content, suffix)
            if found is not None or code is not None:
                return Detection(found, code)
            if suffix not in extract.TEXT_SUFFIXES:
                code = convert.text_refusal(content)
                if code is None and mhtml.recognised(content):
                    return self._mime(content)
                return Detection(None, code) if code else Detection("text")
        if suffix in extract.TEXT_SUFFIXES and mhtml.recognised(content):
            return self._mime(content)
        if suffix == ".txt":
            try:
                extract.gemini(content, self.root, self.settings)
                return Detection("gemini-txt")
            except (extract.ExtractionError, UnicodeDecodeError):
                return Detection("text")
        if suffix in extract.TEXT_SUFFIXES:
            return Detection("text")
        return Detection(None)

    @staticmethod
    def _mime(content):
        try:
            mhtml.payload(content)
        except mhtml.MhtmlError as error:
            return Detection(None, error.code)
        except Exception:  # noqa: BLE001 - the reader contains its own faults; this is the last guard
            return Detection(None, "mime-malformed")
        return Detection("mhtml")

    @staticmethod
    def _paged(content, suffix):
        format = "pdf" if suffix == PDF_SUFFIX else "image"
        if not content:
            return Detection(None, "unsupported_type")
        magic = b"%PDF-" if format == "pdf" else PNG if suffix == ".png" else JPEG
        if not content.startswith(magic):
            return Detection(None, "type_mismatch")
        refusal = pdf_image.pixel_refusal(content, format)
        return Detection(format, refusal.replace("_", "-")) if refusal else Detection(format)

    # Extraction

    def extract(self, version, content, *, format, name=""):
        self._claimed(format)
        if hashlib.sha256(content).hexdigest() != version.sha256:
            raise ExtractionFailure(VERSION_MISMATCH, "Content differs from the retained version")
        limit = extract.source_limit(format) if format in TEXT_FAMILY else SOURCE_LIMIT
        if len(content) > limit:
            raise ExtractionFailure("over-limit", "Source exceeds size limit")
        engine = self.engine(format)
        payload = self.payload(format, content, name)
        from tools.context_index import confidence
        reasons = tuple(item["code"] for item in confidence.for_rendition({"payload": payload}, None, None)["reasons"])
        return Rendition(version.version_id, format, engine, extract.digest(extract.encoded(payload)), reasons, payload)

    def payload(self, format, content, name=""):
        """The engine's payload of ``content`` read as ``format`` (what ``extract`` wraps in a ``Rendition``).

        Local adapter only (``registry.local_extraction``), not part of the port: intake's parse workers call it for the payload alone, so a parse is
        not encoded and hashed twice. A refusal raises ``ExtractionFailure``.
        """
        self._claimed(format)
        name = name or "source"
        try:
            if format in TEXT_FAMILY:
                return extract.parse_payload(format, content, self.root, self.settings)
            if format in CONVERTED:
                return self._converted(format, content, name)
            paths, work = pdf_image.runtime(self._instance()), pdf_image.work_directory(self._instance())
            if format == "pdf":
                return pdf_pages.convert(content, name, paths, work)[0]
            return pdf_image.convert(content, name, "image", paths, work)[0]
        except ExtractionFailure:
            raise
        except extract.ExtractionError as error:  # includes conversion refusals and failed PDF/image reads
            cause = error.__cause__  # a MIME refusal keeps the code ``detect`` reports for the same bytes
            code = cause.code if isinstance(cause, mhtml.MhtmlError) else getattr(error, "code", EXTRACTION_REFUSED)
            raise ExtractionFailure(code, str(error)) from error
        except bounded.BoundedError as error:
            raise ExtractionFailure(error.code, str(error)) from error

    def _converted(self, format, content, name):
        suffix = Path(name).suffix.lower()
        if suffix not in convert.FORMATS[format]:
            suffix = sorted(convert.FORMATS[format])[0]
        if format == "office-legacy":
            self._instance()
        with tempfile.TemporaryDirectory(prefix="extract-") as directory:
            path = Path(directory) / ("source" + suffix)
            path.touch(mode=0o600)
            path.write_bytes(content)
            return convert.convert(self.root, format, path, extract.digest(content))

    def _instance(self):
        if self.root is None:
            raise ExtractionFailure(ROOT_REQUIRED, "This format needs an instance root")
        return self.root

    def _claimed(self, format):
        if format not in CAPABILITIES:
            raise ExtractionFailure(UNSUPPORTED_FORMAT, "Unsupported format: " + str(format))

    # Reading a rendition

    def text(self, rendition):
        payload = rendition.payload
        if rendition.format == "odt":
            return "\n".join(node["paragraph_text"] for node in payload["nodes"]
                             if node["member"] == "content.xml" and "paragraph_text" in node)
        # Text, transcript, MIME and converted records keep their own line terminators; the PDF and OCR
        # records are bare lines, so a newline is added to them only.
        bare = payload["format"] in ("pdf-text", "ocr", "pdf-pages")
        return "".join(line["text"] + "\n" if bare else line["text"] for line in payload["lines"])

    def pages(self, rendition):
        """The page numbers of the rendition's own page inventory, so a page without text is still listed."""
        return tuple(sorted(entry["page"] for entry in rendition.payload.get("pages", ())))

    def metadata(self, rendition):
        if rendition.format != "odt":
            return {}
        return {node["tag"].rpartition("}")[2]: node["text"].strip() for node in rendition.payload["nodes"]
                if node["member"] == "meta.xml" and node["text"].strip()}

    @staticmethod
    def reader_version(format):
        """The suffix of a format's extraction request names: it changes when the reader does, so intake
        extracts a document again instead of reusing stages made by an older reader."""
        if format in convert.FORMATS:
            return convert.request_version(format)
        return "-m%d" % mhtml.METHOD_VERSION if format == "mhtml" else ""

    # The catalog lifecycle (prepare / register) the intake ledger still drives per module

    @staticmethod
    def lifecycle(format):
        """The module that prepares and registers ``format``'s rendition in the catalog: PDF pages, images, the
        Office/RTF converter or the text-family extractor. Local adapter only; it is not part of the port."""
        if format in pdf_pages.FORMATS:
            return pdf_pages
        if format in pdf_image.FORMATS:
            return pdf_image
        return convert if format in convert.FORMATS else extract
