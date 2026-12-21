"""The ``docbank`` Extractor backend (Kata 40v7): renditions read from a docbank daemon over its HTTP API.

The retained version already lives in docbank (``DocbankDocumentStore.put``), so ``extract`` sends no bytes: it
checks that ``content`` is the retained version, asks the daemon for the rendition of ``(node, version, profile)``
(``POST /api/v1/renditions/select``) and, when none exists yet, plans and runs the profile
(``/processing/plans`` and ``/processing/jobs``). The daemon owns detection, inspection and the readers; this module
only maps its answers onto ``Rendition``:

- **Claims** come from the daemon's ``format-coverage/v1`` snapshot (``GET /api/v1/formats/capabilities``). A format
  is claimed (``retain``, ``text`` and, for PDF, ``pages``) only when the daemon reports its ``text`` capability as
  ``qualified``: a claim is only as good as a fixture that exercised it. Any other state is the reason the format is
  unavailable here (``docbank-text-unsupported``, ``docbank-text-unqualified``, ``docbank-text-unknown``). ``detect`` is not claimed: docbank inspects bytes after upload, so ``detect``
  only maps a file extension through the snapshot. ``metadata`` is not claimed either.
- **Engine identity** is the fingerprint of the configured processing profile (``GET /processing/profiles``), which
  covers the rendition provider and every policy value, so a changed reader is a changed engine.
- **Confidence reasons** map docbank's rendition warnings: ``converted_format`` to ``converted-format``,
  ``machine_ocr`` to ``machine-ocr`` and ``partial_ocr_failure`` (or a ``partial`` rendition) to
  ``incomplete-rendition``. A PDF text layer, which docbank reads without a warning, is ``converted-format`` as in
  the local backend. ``degraded_provenance`` and ``external_references_blocked`` add no reason.
- **Text** is docbank's sanitized Markdown body, checked against the daemon's size, hash and digest trailer and the
  envelope's own ``body_sha256`` before it is used.

**PDF layout and scans.** docbank's daemon reads a PDF text layer and has no daemon-side OCR, and its Docling provider
is only a client of an operator-run Docling Serve (see ``docs/design/docbank-extractor.md``). With ``layout="local"``
the formats in ``LAYOUT`` (``pdf``, ``image``) stay with the local Docling worker behind this same port: their
availability, engine identity, extraction and text are the local backend's, and every other format is docbank's.

The processing profile must already hold consent (an operator grants it once, ``docbank processing build
--consent``); a profile that needs consent fails ``consent-required`` and nothing is granted here. A plan whose
flow leaves the machine (any trust boundary but ``local_process``) is refused ``non-local-profile`` before any byte
is processed: this backend never sends a document to a hosted or networked provider. A transport or
daemon refusal raises ``ExtractionFailure`` with the client's short code; messages never hold document text.
"""
import hashlib
import json
import re
import time

from tools.extraction import extract as extract_module
from tools.substrate import docbank_client
from tools.substrate.errors import (
    BACKEND_CONFIG, BACKEND_UNAVAILABLE, DAEMON_UPGRADE_REQUIRED, EXTRACTION_REFUSED, UNSUPPORTED_FORMAT, VERSION_MISMATCH,
    ExtractionFailure, SubstrateFailure)
from tools.substrate.values import Detection, Rendition

CONTRACT = "format-coverage/v1"
ENVELOPE = "docbank-sanitized-markdown/v1"
MAX_RENDITION = 64 << 20
JSON = {"Content-Type": "application/json"}
JOB_WAIT = 120.0
LAYOUT = ("pdf", "image")

# Librarian format -> docbank catalog id. Several Librarian formats read one docbank row.
# ``gemini-txt`` has no docbank row: docbank reads a Gemini transcript as plain text, not as speaker turns, so the
# format is reported ``docbank-text-unknown`` instead of being claimed as a different reading.
CATALOG = {"text": "txt", "gemini-txt": "gemini-txt", "mhtml": "mhtml", "odt": "odt", "docx": "docx", "xlsx": "xlsx",
           "pptx": "pptx", "vsdx": "vsdx", "rtf": "rtf", "office-legacy": "doc", "pdf": "pdf", "image": "png"}
# Formats whose text is converted from a richer layout, so the local backend labels them ``converted-format``.
CONVERTED = frozenset({"pdf", "docx", "xlsx", "pptx", "vsdx", "rtf", "office-legacy"})
WARNING_REASONS = {"converted_format": "converted-format", "machine_ocr": "machine-ocr",
                   "partial_ocr_failure": "incomplete-rendition"}
SUFFIXES = {".txt": "text", ".md": "text", ".mhtml": "mhtml", ".mht": "mhtml", ".odt": "odt", ".docx": "docx",
            ".xlsx": "xlsx", ".pptx": "pptx", ".vsdx": "vsdx", ".rtf": "rtf", ".doc": "office-legacy",
            ".xls": "office-legacy", ".ppt": "office-legacy", ".vsd": "office-legacy", ".pdf": "pdf",
            ".png": "image", ".jpg": "image", ".jpeg": "image"}
PAGE = re.compile(r"^\s+page: (\d+)$", re.M)
FIELD = re.compile(r'^\s+(\w+): "?([^"\n]*)"?$', re.M)
FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)


def _failure(error):
    """The ``ExtractionFailure`` for a client-level refusal (the client raises its document-store failure type)."""
    return error if isinstance(error, ExtractionFailure) else ExtractionFailure(error.code, str(error))


class DocbankExtractor:
    name = "docbank"

    def __init__(self, client, *, profile, root=None, local=None):
        if not isinstance(profile, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,127}", profile):
            raise ExtractionFailure(BACKEND_CONFIG, "The docbank extraction profile is required and must be a profile name (extraction_profile in config/docbank.local.json, or profile=)")
        self.client, self.profile, self.root, self.local = client, profile, root, local
        self._coverage = self._fingerprint = None

    def _delegated(self, format):
        return self.local is not None and format in LAYOUT

    # -- the daemon's claims ------------------------------------------------------------------------------

    def _snapshot(self):
        if self._coverage is None:
            response = self._send("GET", "/api/v1/formats/capabilities")
            if response.status == 404:
                raise ExtractionFailure(DAEMON_UPGRADE_REQUIRED, "The docbank daemon has no format capability endpoint")
            if response.status != 200:
                raise _failure(docbank_client.refusal(response))
            value = response.json()
            if value.get("contract_version") != CONTRACT:
                raise ExtractionFailure(DAEMON_UPGRADE_REQUIRED, "The docbank daemon does not report " + CONTRACT)
            self._coverage = {row["id"]: row for row in value["formats"]}
        return self._coverage

    def _state(self, format):
        row = self._snapshot().get(CATALOG[format])
        return row["capabilities"]["text"]["state"] if row else "unknown"

    def capabilities(self):
        found = {}
        for format in CATALOG:
            if not self._delegated(format) and not self._profile():
                continue
            if self._delegated(format):
                found[format] = self.local.capabilities()[format]
            elif self._state(format) == "qualified":
                found[format] = frozenset({"retain", "text", "pages"} if format == "pdf" else {"retain", "text"})
        return found

    def available(self, format):
        self._claimed(format)
        if self._delegated(format):
            return self.local.available(format)
        state = self._state(format)
        if state != "qualified":
            return "docbank-text-" + state.replace("_", "-")
        return None if self._profile() else "docbank-profile-unavailable"

    def engine(self, format):
        self._claimed(format)
        if self._delegated(format):
            return self.local.engine(format)
        profile = self._profile()
        if profile is None:
            raise ExtractionFailure("docbank-profile-unavailable", "The docbank daemon has no executable profile " + self.profile)
        return profile

    def detect(self, content, *, name):
        """The format ``name``'s extension implies, when the daemon's snapshot lists that catalog row. docbank
        detects content when it ingests the bytes and has no detect call for loose bytes, so ``detect`` is not a
        claimed capability: it only names the format a file is likely to be, and refuses nothing."""
        found = SUFFIXES.get("." + name.rpartition(".")[2].lower()) if "." in name else None
        if self._delegated(found):
            return self.local.detect(content, name=name)
        return Detection(found if found and CATALOG[found] in self._snapshot() else None)

    def _profile(self):
        """The fingerprint of the configured profile, or None when the daemon does not list it as executable."""
        if self._fingerprint is None:
            profiles = self._json("GET", "/api/v1/processing/profiles")
            self._fingerprint = next((p["fingerprint"] for p in profiles if p["name"] == self.profile), None)
        return self._fingerprint

    # -- extraction ---------------------------------------------------------------------------------------

    def extract(self, version, content, *, format, name=""):
        self._claimed(format)
        if self._delegated(format):
            return self.local.extract(version, content, format=format, name=name)
        if hashlib.sha256(content).hexdigest() != version.sha256:
            raise ExtractionFailure(VERSION_MISMATCH, "Content differs from the retained version")
        refusal = self.available(format)
        if refusal is not None:
            raise ExtractionFailure(refusal, "docbank cannot read this format here: " + refusal)
        selector = {"node_id": int(version.document_id), "content_version_id": version.version_id, "profile": self.profile}
        found = self._select(selector)
        if found is None:
            self._build(selector)
            found = self._select(selector)
        if found is None:
            raise ExtractionFailure(EXTRACTION_REFUSED, "docbank published no rendition")
        return self._rendition(version, format, found)

    def published(self, version, content, *, format, name=""):
        """``extract`` that never starts processing: the rendition the daemon already published for the version
        under the configured profile, else ``no-rendition``. For read-only checks (the parity gate)."""
        self._claimed(format)
        if self._delegated(format):
            return self.local.extract(version, content, format=format, name=name)
        if hashlib.sha256(content).hexdigest() != version.sha256:
            raise ExtractionFailure(VERSION_MISMATCH, "Content differs from the retained version")
        refusal = self.available(format)
        if refusal is not None:
            raise ExtractionFailure(refusal, "docbank cannot read this format here: " + refusal)
        found = self._select({"node_id": int(version.document_id), "content_version_id": version.version_id,
                              "profile": self.profile})
        if found is None:
            raise ExtractionFailure("no-rendition", "docbank has published no rendition of this version")
        return self._rendition(version, format, found)

    def _select(self, selector):
        """The verified rendition ``(headers, markdown bytes)`` of the selector, or None when none is published."""
        response = self._send("POST", "/api/v1/renditions/select", headers=JSON,
                              body=json.dumps({"selector": selector, "max_bytes": MAX_RENDITION}).encode())
        if response.status == 404:
            return None
        if response.status != 200:
            raise _failure(docbank_client.refusal(response))
        header, body = response.headers, response.body
        digest = hashlib.sha256(body).hexdigest()
        trailer = docbank_client.digest_header(response.trailers.get("content-digest"))
        if digest != header.get("X-Docbank-Blob-Hash") or str(len(body)) != header.get("X-Docbank-Blob-Size") \
                or trailer != digest or header.get("X-Docbank-Content-Version") != selector["content_version_id"]:
            raise ExtractionFailure("integrity-mismatch", "docbank rendition bytes do not match their recorded hash")
        return header, body

    def _build(self, selector):
        plan = self._send("POST", "/api/v1/processing/plans", headers=JSON, body=json.dumps({"selector": selector}).encode())
        if plan.status != 200:
            raise _failure(docbank_client.refusal(plan))
        planned = plan.json()
        if planned.get("rendition_ineligible_reason"):
            raise ExtractionFailure(planned["rendition_ineligible_reason"].replace("_", "-"),
                                    "docbank refused the source: " + planned["rendition_ineligible_reason"])
        if any(flow.get("trust_boundary") != "local_process" for flow in planned.get("flow", [])) or not planned.get("flow"):
            raise ExtractionFailure("non-local-profile", "The docbank profile does not run entirely on the daemon host")
        if planned.get("consent_required"):
            raise ExtractionFailure("consent-required", "The docbank profile has no processing consent; an operator grants it once")
        job = self._send("POST", "/api/v1/processing/jobs", headers=JSON, body=json.dumps({
            "selector": selector, "plan_fingerprint": planned["fingerprint"], "consent": False}).encode())
        if job.status == 428:
            raise ExtractionFailure("consent-required", "The docbank profile has no processing consent; an operator grants it once")
        if job.status != 200:
            raise _failure(docbank_client.refusal(job))
        records = [json.loads(line) for line in job.body.splitlines() if line.strip()]
        status = next((r["status"] for r in reversed(records) if r.get("terminal") and r.get("type") == "status"), None)
        if status is None:
            first = next((r["job"]["id"] for r in records if r.get("type") == "job"), None)
            if first is None:
                raise ExtractionFailure(BACKEND_UNAVAILABLE, "docbank ended the job stream without a job")
            status = self._wait(first)
        if status.get("state") != "completed":
            code = status.get("failure_code")
            raise ExtractionFailure(code.replace("_", "-") if isinstance(code, str) and code else EXTRACTION_REFUSED,
                                    "docbank did not complete the rendition job")

    def _wait(self, job_id):
        deadline = time.monotonic() + JOB_WAIT
        while time.monotonic() < deadline:
            status = self._json("GET", "/api/v1/processing/jobs/" + job_id)
            if status.get("state") in ("completed", "failed", "canceled", "cancelled"):
                return status
            time.sleep(0.25)
        raise ExtractionFailure(BACKEND_UNAVAILABLE, "The docbank rendition job did not finish in time")

    def _rendition(self, version, format, found):
        header, body = found
        decoded = body.decode("utf-8", "strict")
        match = FRONT.match(decoded)
        if match is None:
            raise ExtractionFailure(EXTRACTION_REFUSED, "docbank rendition has no envelope")
        fields = dict(FIELD.findall(match.group(1)))
        text = decoded[match.end():]  # the match offsets are characters, not bytes
        if fields.get("contract") != ENVELOPE or hashlib.sha256(text.encode()).hexdigest() != fields.get("body_sha256") \
                or fields.get("sha256") != version.sha256:
            raise ExtractionFailure("integrity-mismatch" if fields.get("sha256") == version.sha256 else VERSION_MISMATCH,
                                    "docbank rendition does not match its envelope or the retained version")
        warnings = [w for w in (header.get("X-Docbank-Rendition-Warnings") or "").split(",") if w]
        completeness = header.get("X-Docbank-Rendition-Completeness") or fields.get("completeness", "")
        pages = sorted({int(n) for n in PAGE.findall(match.group(1))})
        payload = {"format": "docbank-markdown", "unit_kind": fields.get("unit_kind", ""), "completeness": completeness,
                   "warnings": warnings, "pages": [{"page": n} for n in pages], "body_sha256": fields["body_sha256"],
                   "markdown": text}
        return Rendition(version.version_id, format, self.engine(format),
                         extract_module.digest(extract_module.encoded(payload)),
                         self._reasons(format, warnings, completeness), payload)

    @staticmethod
    def _reasons(format, warnings, completeness):
        from tools.context_index import confidence
        codes = {WARNING_REASONS[w] for w in warnings if w in WARNING_REASONS}
        if format in CONVERTED:
            codes.add("converted-format")
        if completeness == "partial":
            codes.add("incomplete-rendition")
        return tuple(item["code"] for item in confidence.label(confidence.reason(code) for code in codes)["reasons"])

    # -- reading a rendition ------------------------------------------------------------------------------

    def text(self, rendition):
        return self.local.text(rendition) if self._delegated(rendition.format) else rendition.payload["markdown"]

    def pages(self, rendition):
        if self._delegated(rendition.format):
            return self.local.pages(rendition)
        return tuple(entry["page"] for entry in rendition.payload["pages"]) if rendition.format == "pdf" else ()

    def metadata(self, rendition):
        return self.local.metadata(rendition) if self._delegated(rendition.format) else {}

    # -- plumbing -----------------------------------------------------------------------------------------

    @staticmethod
    def _claimed(format):
        if format not in CATALOG:
            raise ExtractionFailure(UNSUPPORTED_FORMAT, "Unsupported format: " + str(format))

    def _send(self, method, path, **options):
        try:
            return self.client.send(method, path, **options)
        except SubstrateFailure as error:
            raise _failure(error) from error

    def _json(self, method, path, **options):
        response = self._send(method, path, **options)
        if response.status != 200:
            raise _failure(docbank_client.refusal(response))
        try:
            return response.json()
        except SubstrateFailure as error:
            raise _failure(error) from error
