"""Before/after eval for the docbank Extractor backend (Kata 40v7).

``python -m tests.docbank_extractor_eval`` reads one synthetic multi-format corpus (every format the Extractor port
claims, several distinct documents each) through each backend: ``local`` and, when the registry has it and
``DOCBANK_BIN`` names a binary, ``docbank`` against a scratch API-only daemon whose ``librarian-local-text`` profile runs
the daemon's local readers. Per format it reports:

- ``claimed``: whether the backend claims the format here, else the short code (a docbank coverage state) that says why not;
- ``success``: documents extracted, out of the corpus;
- ``equivalent_to_local``: documents whose normalized text (case, whitespace and Markdown punctuation removed) equals the
  local backend's, with the least similarity of the rest, or why the local backend cannot read the format here. The local PDF, image and legacy Office reads run on the unit-test
  stand-ins for the unprovisioned Docling and LibreOffice runtimes, which return fixed text, so for those formats nothing
  is compared;
- ``reasons_agree``: documents whose confidence reasons equal the local backend's;
- ``engine``: the first 12 characters of the engine identity (the daemon's profile fingerprint or the local extractor hash);
- ``p50_ms`` / ``p95_ms``: extraction time per document, a first read that builds the rendition.

On the PR base commit ``docbank`` is not a registered Extractor backend, so it reports ``available: false`` (before).
Every document is synthetic text written here; no instance data is read."""
import contextlib
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from unittest import mock

from tests import pdf_fixtures
from tests.test_convert import RTF, docx, fake_soffice, pptx, vsdx, xlsx
from tests.test_mhtml import html_part, image_part, message
from tests.test_substrate_local_extractor import GEMINI, image_attempt, odt, pages_unit
from tools.extraction import office_runtime, pdf_image, pdf_pages
from tools.substrate import registry
from tools.substrate.errors import ExtractionFailure
from tools.substrate.values import Version

# The local backend reads these through stand-ins here (the pinned Docling runtime and LibreOffice are not provisioned),
# and a stand-in returns fixed text whatever the document holds, so their text is not comparable to a real read.
STANDIN = frozenset({"office-legacy", "pdf", "image"})
DOCUMENTS = 5  # distinct documents per format
FORMATS = ("text", "gemini-txt", "mhtml", "odt", "docx", "xlsx", "pptx", "vsdx", "rtf", "office-legacy", "pdf", "image")
NAMES = {"text": "notes.md", "gemini-txt": "Sync - Notes by Gemini.txt", "mhtml": "export.doc", "odt": "plan.odt",
         "docx": "plan.docx", "xlsx": "book.xlsx", "pptx": "deck.pptx", "vsdx": "flow.vsdx", "rtf": "memo.rtf",
         "office-legacy": "old.doc", "pdf": "plan.pdf", "image": "scan.png"}


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def corpus(number):
    """``{format: bytes}`` of document ``number``: each carries a token only that number has, so every document is its own version."""
    token = "synthetic-%d" % number
    html = ("<html><body><h1>Heading %s</h1><p>Alpha beta gamma %s.</p><table><tr><th>Field</th><th>Rule</th></tr>"
            "<tr><td>Code</td><td>Required</td></tr></table><ul><li>First</li><li>Second</li></ul></body></html>" % (token, token))
    return {
        "text": ("Line one %s\r\nLine two\r\n" % token).encode(),
        "gemini-txt": GEMINI + (b"Alex: token %s\n" % token.encode()),
        "mhtml": message(html_part(html), image_part()),
        "odt": odt(token),
        "docx": docx(),
        "xlsx": xlsx(),
        "pptx": pptx(),
        "vsdx": vsdx(),
        "rtf": RTF + b"%s" % token.encode(),
        "office-legacy": convert_ole(number),
        "pdf": pdf_fixtures.text_pdf(["Page one %s" % token, "Page two %s" % token]),
        "image": pdf_fixtures.png(8 + number, 8),
    }


def convert_ole(number):
    return b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes([number]) * 64


def normal(text):
    """Text without case, Markdown escapes and punctuation, as one run of words: what both backends mean to say."""
    return " ".join(re.sub(r"[^0-9a-z]+", " ", text.lower().replace("\\", "")).split())


def percentile(values, fraction):
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(fraction * len(ordered)))], 1)


@contextlib.contextmanager
def local_stand_ins():
    """The local backend with the stand-ins the unit contract uses for the pinned Docling runtime and LibreOffice (they
    are not provisioned here), so its ``office-legacy``, ``pdf`` and ``image`` read as the contract fixtures do."""
    with contextlib.ExitStack() as stack:
        tools = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        fake_soffice(tools, docx())
        stack.enter_context(mock.patch.dict(os.environ, {office_runtime.RUNTIME_ENV: str(tools / "soffice"),
                                                         office_runtime.SANDBOX_ENV: "none"}))
        office_runtime.reset()
        stack.callback(office_runtime.reset)
        stack.enter_context(mock.patch.object(pdf_pages, "_run", pages_unit))
        stack.enter_context(mock.patch.object(pdf_image, "_attempt", image_attempt))
        yield


def read(backend, format, raw, retain):
    """``(rendition or failure code, milliseconds)`` of one extraction of ``raw`` as ``format``."""
    version = retain(raw, NAMES[format])
    started = time.perf_counter()
    try:
        rendition = backend.extract(version, raw, format=format, name=NAMES[format])
    except ExtractionFailure as error:
        return error.code, 1000 * (time.perf_counter() - started)
    return rendition, 1000 * (time.perf_counter() - started)


def run_backend(backend, retain):
    claimed = backend.capabilities()
    results = {}
    for format in FORMATS:
        if format not in claimed:
            results[format] = {"claimed": False, "skip": backend.available(format) or "not-claimed"}
            continue
        entries = []
        for number in range(DOCUMENTS):
            entries.append(read(backend, format, corpus(number)[format], retain))
        results[format] = {"claimed": True, "renditions": [e[0] for e in entries], "ms": [e[1] for e in entries],
                           "backend": backend}
    return results


def summarise(mine, local):
    report = {}
    for format in FORMATS:
        found = mine[format]
        if not found["claimed"]:
            report[format] = {"claimed": False, "skip": found["skip"]}
            continue
        done = [r for r in found["renditions"] if not isinstance(r, str)]
        entry = {"claimed": True, "success": "%d/%d" % (len(done), DOCUMENTS), "failures": sorted({r for r in found["renditions"] if isinstance(r, str)}),
                 "p50_ms": percentile(found["ms"], 0.5), "p95_ms": percentile(found["ms"], 0.95)}
        if done:
            entry["engine"] = done[0].engine[:12]
        reference = local[format]
        if local is mine:
            pass
        elif not reference["claimed"]:
            entry["equivalent_to_local"] = "local: " + reference.get("skip", "not-claimed")
        elif format in STANDIN:
            entry["equivalent_to_local"] = entry["reasons_agree"] = "not comparable: the local read uses a runtime stand-in here"
        else:
            pairs = [(a, b) for a, b in zip(found["renditions"], reference["renditions"]) if not isinstance(a, str) and not isinstance(b, str)]
            texts = [(normal(found["backend"].text(a)), normal(reference["backend"].text(b))) for a, b in pairs]
            entry["equivalent_to_local"] = "%d/%d" % (sum(x == y for x, y in texts), len(texts))
            entry["least_similarity"] = round(min((difflib.SequenceMatcher(None, x, y).ratio() for x, y in texts), default=1.0), 3)
            entry["reasons_agree"] = "%d/%d" % (sum(a.confidence_reasons == b.confidence_reasons for a, b in pairs), len(pairs))
        report[format] = entry
    return report


def instance():
    directory = tempfile.TemporaryDirectory()
    root = Path(directory.name) / "instance"
    root.mkdir()
    return directory, root


def report():
    result = {}
    directory, root = instance()
    try:
        with local_stand_ins():
            local = registry.extractor("local", root=root)
            versions = lambda raw, name: Version("v-" + sha(raw)[:8], "d-1", sha(raw), len(raw))
            local_results = run_backend(local, versions)
            result["local"] = {"available": True, "formats": summarise(local_results, local_results)}
            if "docbank" not in registry.BACKENDS["extractor"]:
                result["docbank"] = {"available": False, "reason": "no docbank extractor backend is registered"}
                return result
            from tests import docbank_daemon
            if not docbank_daemon.binary():
                result["docbank"] = {"available": False, "reason": docbank_daemon.SKIP}
                return result
            daemon = docbank_daemon.Daemon(extra_config=docbank_daemon.RENDITION_CONFIG)
            try:
                store = registry.document_store("docbank", url=daemon.url, api_key=daemon.key)
                grant_consent(store)
                backend = registry.extractor("docbank", root=root, url=daemon.url, api_key=daemon.key,
                                             profile=docbank_daemon.RENDITION_PROFILE)

                def retain(raw, name):
                    return store.put(raw, expected_sha256=sha(raw), provenance={"origin_key": "receipt:" + sha(raw)[:24], "name": name})
                found = run_backend(backend, retain)
                result["docbank"] = {"available": True, "formats": summarise(found, local_results)}
            finally:
                daemon.stop()
    finally:
        directory.cleanup()
    return result


def grant_consent(store):
    """What an operator does once: review the profile's plan and grant consent (this is not the backend's job)."""
    from tests import docbank_daemon
    raw = b"Synthetic consent document\n"
    version = store.put(raw, expected_sha256=sha(raw), provenance={"origin_key": "receipt:consent", "name": "consent.pdf"})
    selector = {"node_id": int(version.document_id), "content_version_id": version.version_id,
                "profile": docbank_daemon.RENDITION_PROFILE}
    headers = {"Content-Type": "application/json"}
    plan = store.client.call("POST", "/api/v1/processing/plans", headers=headers, body=json.dumps({"selector": selector}).encode())
    store.client.call("POST", "/api/v1/processing/consent/grants", headers=headers, body=json.dumps({
        "selector": selector, "plan_fingerprint": plan.json()["fingerprint"]}).encode())


if __name__ == "__main__":
    json.dump(report(), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
