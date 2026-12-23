"""Synthetic fixtures behind the format-coverage matrix (``format_coverage.py``).

Every fixture builds a tiny document from nothing but this file (and ``tests/pdf_fixtures.py`` for PDFs
and PNGs), runs the real extractor on it and asserts what that extractor must produce. A fixture raises
when it fails and returns nothing when it passes. No fixture reads an instance's documents, and each
works in a private scratch directory that is removed afterwards.

A passing fixture shows that this extractor build handled one synthetic document in this runtime. It is
not an accuracy measurement on real documents (OCR accuracy on real scans stays unmeasured).
"""
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import tarfile
import zipfile

from tools import policy
from tools.extraction import convert, extract, mhtml, office_runtime, pdf_image, pdf_pages

TOOLKIT = Path(__file__).resolve().parents[1]
SENTENCE = "Synthetic coverage sentence"
FOX = "The quick brown fox jumps over the lazy dog number %d."


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def joined(payload):
    return " ".join(line["text"] for line in payload["lines"])


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def pdf_fixtures():
    """``tests/pdf_fixtures.py`` loaded by path (the toolkit ships it; ``tests`` need not be importable)."""
    path = TOOLKIT / "tests" / "pdf_fixtures.py"
    spec = importlib.util.spec_from_file_location("coverage_pdf_fixtures", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Synthetic samples, one per format.

TEXT = b"\xef\xbb\xbf" + (SENTENCE + " one\r\n").encode() + (SENTENCE + " two\n").encode()
GEMINI = b"Summary\nDecided synthetic things.\nTranscript\nAlex: " + SENTENCE.encode() + b"\n"
MHTML = (b"MIME-Version: 1.0\r\nContent-Type: multipart/related; boundary=\"----=_Part_1\"\r\n\r\n"
         b"------=_Part_1\r\nContent-Type: text/html; charset=utf-8\r\n"
         b"Content-Transfer-Encoding: quoted-printable\r\n\r\n"
         b"<html><body><p>Synthetic coverage=\r\n sentence</p></body></html>\r\n"
         b"------=_Part_1--\r\n")
RTF = rb"{\rtf1\ansi Synthetic coverage sentence\par}"
OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="%s"' % OFFICE
P = ('xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
     'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="%s"' % OFFICE)
V = 'xmlns="http://schemas.microsoft.com/office/visio/2012/main" xmlns:r="%s"' % OFFICE
R = 'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"'


def package(parts):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, value in {"[Content_Types].xml": "<Types/>", **parts}.items():
            archive.writestr(zipfile.ZipInfo(name, (2024, 1, 1, 0, 0, 0)), value, zipfile.ZIP_DEFLATED)
    return buffer.getvalue()


def relationships(kind, target, ident):
    return '<Relationships %s><Relationship Id="%s" Type="http://x/%s" Target="%s"/></Relationships>' % (
        R, ident, kind, target)


def docx():
    return package({"word/document.xml": "<w:document %s><w:body><w:p><w:r><w:t>%s</w:t></w:r></w:p></w:body>"
                                         "</w:document>" % (W, SENTENCE)})


def xlsx():
    return package({
        "xl/workbook.xml": '<workbook %s><sheets><sheet name="Codes" sheetId="1" r:id="rId1"/></sheets></workbook>' % S,
        "xl/_rels/workbook.xml.rels": relationships("worksheet", "worksheets/sheet1.xml", "rId1"),
        "xl/worksheets/sheet1.xml": ('<worksheet %s><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>%s</t></is>'
                                     "</c></row></sheetData></worksheet>" % (S, SENTENCE))})


def pptx():
    shape = ('<p:sp><p:nvSpPr><p:cNvPr id="1" name="t"/><p:cNvSpPr/><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr>'
             "<p:txBody><a:p><a:r><a:t>%s</a:t></a:r></a:p></p:txBody></p:sp>" % SENTENCE)
    return package({
        "ppt/presentation.xml": ('<p:presentation %s><p:sldIdLst><p:sldId id="256" r:id="rA"/></p:sldIdLst>'
                                 "</p:presentation>" % P),
        "ppt/_rels/presentation.xml.rels": relationships("slide", "slides/slide1.xml", "rA"),
        "ppt/slides/slide1.xml": "<p:sld %s><p:cSld><p:spTree>%s</p:spTree></p:cSld></p:sld>" % (P, shape)})


def vsdx():
    return package({
        "visio/document.xml": "<VisioDocument/>",
        "visio/pages/pages.xml": '<Pages %s><Page ID="0" NameU="Flow"><Rel r:id="rId1"/></Page></Pages>' % V,
        "visio/pages/_rels/pages.xml.rels": relationships("page", "page1.xml", "rId1"),
        "visio/pages/page1.xml": ('<PageContents %s><Shapes><Shape ID="1"><Text>%s</Text></Shape></Shapes>'
                                  "</PageContents>" % (V, SENTENCE))})


def odt():
    office = extract.NS["office"]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        archive.writestr("content.xml", '<office:document-content xmlns:office="%s" xmlns:text="%s"><office:body>'
                         "<office:text><text:p>%s</text:p></office:text></office:body></office:document-content>"
                         % (office, extract.NS["text"], SENTENCE))
        archive.writestr("meta.xml", '<office:document-meta xmlns:office="%s"><office:meta/></office:document-meta>'
                         % office)
        archive.writestr("META-INF/manifest.xml", "<manifest/>")
    return buffer.getvalue()


FODT = ('<?xml version="1.0" encoding="UTF-8"?>\n'
        '<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" office:version="1.3" '
        'office:mimetype="application/vnd.oasis.opendocument.text"><office:body><office:text>'
        "<text:p>%s</text:p></office:text></office:body></office:document>\n" % SENTENCE)
LEGACY_HEADER = convert.OLE + b"\0" * 64
OOXML = {"docx": (docx, ".docx"), "xlsx": (xlsx, ".xlsx"), "pptx": (pptx, ".pptx"), "vsdx": (vsdx, ".vsdx"),
         "rtf": (lambda: RTF, ".rtf")}
SOURCES = {
    "text": (lambda: TEXT, ".txt"), "gemini-txt": (lambda: GEMINI, ".txt"), "mhtml": (lambda: MHTML, ".doc"),
    "odt": (odt, ".odt"), **OOXML, "office-legacy": (lambda: LEGACY_HEADER, ".doc"),
}


def zip_sample():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("alpha.txt", "alpha\n")
        archive.writestr("dir/beta.txt", "beta\n")
        archive.writestr("../escape.txt", "unsafe\n")
    return buffer.getvalue()


def tar_sample():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, body in (("alpha.txt", b"alpha\n"), ("dir/beta.txt", b"beta\n")):
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
        link = tarfile.TarInfo("link")
        link.type, link.linkname = tarfile.SYMTYPE, "alpha.txt"
        archive.addfile(link)
    return buffer.getvalue()


# Detection: content, never the suffix alone, decides the format.

NEGATIVE = {
    "text": b"\xff\xfe\x00bad", "gemini-txt": b"plain notes\n", "mhtml": b"plain notes\n", "odt": b"not a zip",
    "docx": b"PK\x03\x04 not a document", "xlsx": b"PK\x03\x04 not a document", "pptx": b"PK\x03\x04 not a document",
    "vsdx": b"PK\x03\x04 not a document", "rtf": b"plain notes\n",
}


def detect_source(format_name):
    """The sample is recognised as ``format_name``; bytes that are not that format are not admitted as it."""
    from tools.intake import cohort_ingest

    build, suffix = SOURCES[format_name]

    def run(scratch):
        raw, name = build(), "sample" + suffix
        if format_name == "office-legacy":
            # Recognition needs no runtime: only conversion does.
            check(convert.sniff(raw, suffix)[0] == "office-legacy", "legacy OLE header not recognised")
            check(convert.sniff(b"plain bytes", suffix)[0] is None, "plain bytes recognised as a legacy file")
            return
        settings = policy.for_root(scratch.root)[0]
        found = cohort_ingest.judge(name, raw, settings, len(raw))
        check((found["format"], found["disposition"]) == (format_name, "admit"), "sample not admitted: %r" % found)
        other = cohort_ingest.judge(name, NEGATIVE[format_name], settings, len(NEGATIVE[format_name]))
        check(other["disposition"] != "admit" or other["format"] != format_name,
              "non-%s bytes admitted as %s" % (format_name, format_name))
    return run


def detect_runtime_format(format_name):
    """A PDF or image is recognised from its bytes by the cohort reader; a mislabelled file is refused."""
    from tools.intake import cohort_runtime

    def run(scratch):
        library = pdf_fixtures()
        name, raw = ("sample.pdf", library.text_pdf([FOX % 0])) if format_name == "pdf" else (
            "sample.png", library.png())
        path = scratch.work / name
        path.write_bytes(raw)
        found = cohort_runtime.read_disposition(path, {"relative": name})
        check((found["format"], found["disposition"]) == (format_name, "admit"), "sample not admitted: %r" % found)
        path.write_bytes(b"not a document")
        refused = cohort_runtime.read_disposition(path, {"relative": name})
        check(refused["disposition"] == "unreadable", "mislabelled file admitted: %r" % refused)
    return run


def detect_archive(kind):
    from tools.intake import archives

    def run(scratch):
        name = "sample." + kind
        path = scratch.work / name
        path.write_bytes(zip_sample() if kind == "zip" else tar_sample())
        check(archives.kind(name) == kind, "archive suffix not recognised")
        check(archives.read(path, name)["status"] == "expanded", "readable archive refused")
        path.write_bytes(b"not an archive at all")
        manifest = archives.read(path, name)
        check((manifest["status"], manifest["code"]) == ("refused", "archive-unreadable"),
              "unreadable archive not refused: %r" % manifest)
    return run


# Retention: the real upload path stores the exact bytes.

def retain(format_name):
    from tools.intake import upload

    def run(scratch):
        library = pdf_fixtures()
        if format_name == "pdf":
            raw, suffix = library.text_pdf([FOX % 0]), ".pdf"
        elif format_name == "image":
            raw, suffix = library.png(), ".png"
        else:
            build, suffix = SOURCES[format_name]
            raw = build()
        root = scratch.instance()
        value = upload.descriptor(submission_id="coverage-%s-1" % format_name, format_name=format_name,
                                  name="sample" + suffix, actor="format-coverage", reason="Synthetic fixture")
        source = scratch.work / ("sample" + suffix)
        source.write_bytes(raw)
        acknowledgment = upload.submit(root, source, value)
        check(acknowledgment["receipt"]["state"] == "committed", "receipt not committed")
        retained = (root / acknowledgment["original"]["path"]).read_bytes()
        check(retained == raw and acknowledgment["original"]["sha256"] == digest(raw), "retained bytes differ")
    return run


# Extraction: text, metadata and pages.

def extract_text(scratch):
    payload = extract.parse_payload("text", TEXT, scratch.root)
    check(payload["bom_bytes"] == 3 and [r["terminator"] for r in payload["lines"]] == ["crlf", "lf"],
          "BOM or terminators not recorded")
    first = payload["lines"][0]
    check(first["byte_start"] == 3 and first["text"] == SENTENCE + " one\r\n", "byte offsets or text differ")


def extract_gemini(scratch):
    payload = extract.parse_payload("gemini-txt", GEMINI, scratch.root)
    speaker = payload["lines"][-1]
    check(speaker.get("speaker_label_as_written") == "Alex" and speaker["section"] == "transcript",
          "speaker label or section not recorded")
    check(SENTENCE in joined(payload), "transcript text missing")


def extract_mhtml(scratch):
    payload = mhtml.payload(MHTML)
    check(SENTENCE in joined(payload), "HTML text missing")
    check(payload["parts"][0]["charset"] == "utf-8", "part charset not recorded")


def extract_odt(scratch):
    payload = extract.parse_payload("odt", odt(), scratch.root)
    check(any(node.get("paragraph_text") == SENTENCE for node in payload["nodes"]), "paragraph text missing")
    check("content.xml" in payload["xml_sha256"], "XML member hashes not recorded")


def extract_converted(format_name):
    build, suffix = SOURCES[format_name]

    def run(scratch):
        raw = build()
        path = scratch.work / ("sample" + suffix)
        path.write_bytes(raw)
        payload = convert.convert(scratch.root, format_name, path, digest(raw))
        check(SENTENCE in joined(payload), "converted text missing")
        check(payload["conversion"]["source_format"] == format_name, "source format not recorded")
        check(payload["conversion"]["converter"] == convert.CONVERTER, "converter identity not recorded")
    return run


def extract_legacy(scratch):
    with office_runtime.exported(scratch.work, FODT.encode(), ".fodt", "doc") as produced:
        legacy = produced.read_bytes()
    check(legacy.startswith(convert.OLE), "LibreOffice did not produce a legacy binary")
    path = scratch.work / "sample.doc"
    path.write_bytes(legacy)
    payload = convert.convert(scratch.instance(), "office-legacy", path, digest(legacy))
    check(SENTENCE in joined(payload), "legacy converted text missing")
    check(payload["conversion"]["via"] == "docx" and payload["conversion"]["runtime"].get("soffice"),
          "legacy conversion runtime not recorded")


def raster(scratch):
    """``(scanned PDF bytes, PNG bytes)`` of rendered synthetic text, drawn with the Docling runtime's renderer."""

    def build():
        paths = pdf_image.runtime(scratch.root)
        source = scratch.work / "text.pdf"
        source.write_bytes(pdf_fixtures().text_pdf([[FOX % i for i in range(3)]]))
        script = ("import sys, pypdfium2; d = pypdfium2.PdfDocument(sys.argv[1]); "
                  "i = d[0].render(scale=3).to_pil().convert('RGB'); i.save(sys.argv[2]); "
                  "i.save(sys.argv[3], resolution=216)")
        png, scan = scratch.work / "text.png", scratch.work / "scan.pdf"
        subprocess.run([str(paths["python"]), "-I", "-c", script, str(source), str(png), str(scan)],
                       check=True, env={"PATH": os.defpath}, capture_output=True, timeout=120)
        return scan.read_bytes(), png.read_bytes()
    return scratch.memo("raster", build)


def extract_pdf_text_layer(scratch):
    pages = [[FOX % i for i in range(6)], [FOX % i for i in range(6, 12)]]
    payload, _ = pdf_pages.convert(pdf_fixtures().text_pdf(pages), "sample.pdf",
                                   pdf_image.runtime(scratch.root), scratch.work)
    check([entry["outcome"] for entry in payload["pages"]] == ["text-layer"] * 2, "pages not read as text layers")
    check({line["page"] for line in payload["lines"]} == {1, 2}, "lines not numbered by page")
    check(payload["method"]["reader"] == "pypdfium2" and payload["page_count"] == 2, "reader or page count missing")
    check(FOX % 0 in joined(payload) and FOX % 11 in joined(payload), "page text missing")


def extract_pdf_ocr(scratch):
    scan, _ = raster(scratch)
    payload, _ = pdf_pages.convert(scan, "scan.pdf", pdf_image.runtime(scratch.root), scratch.work)
    check([entry["outcome"] for entry in payload["pages"]] == ["ocr"], "scanned page not routed to OCR")
    check(payload["method"]["ocr"] is not None and "quick brown fox" in joined(payload), "OCR text missing")


def extract_image_ocr(scratch):
    _, png = raster(scratch)
    payload, _ = pdf_image.convert(png, "sample.png", "image", pdf_image.runtime(scratch.root), scratch.work)
    check((payload["format"], payload["method"]["kind"]) == ("ocr", "docling-ocr"), "not read by Docling OCR")
    check("quick brown fox" in joined(payload) and payload["method"]["ocr_dpi"], "OCR text or DPI missing")
    check([entry["page"] for entry in payload["pages"]] == [1], "page inventory missing")


# Archive expansion.

def expand(kind):
    from tools.intake import archives

    def run(scratch):
        raw = zip_sample() if kind == "zip" else tar_sample()
        name = "sample." + kind
        path = scratch.work / name
        path.write_bytes(raw)
        store = scratch.work / "archives"
        store.mkdir(mode=0o700)
        with archives.locked(store):
            manifest = archives.expand(store, path, name)
        check(manifest["status"] == "expanded" and manifest["archive"]["sha256"] == digest(raw),
              "archive not expanded")
        found = {member["name"]: member for member in manifest["members"]}
        for member, body in (("alpha.txt", b"alpha\n"), ("dir/beta.txt", b"beta\n")):
            check(found[member]["disposition"] == "extracted" and found[member]["sha256"] == digest(body),
                  member + " not extracted with its hash")
            stored = store / manifest["archive"]["sha256"] / "members" / member
            check(stored.read_bytes() == body, member + " bytes differ")
        refused = ("../escape.txt", "unsafe-name") if kind == "zip" else ("link", None)
        check(found[refused[0]]["disposition"] == ("refused" if kind == "zip" else "skipped"),
              refused[0] + " not kept out of the store")
        check(found[refused[0]]["code"] == (refused[1] or "link"), refused[0] + " has the wrong code")
    return run
