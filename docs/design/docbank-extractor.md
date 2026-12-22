# Docbank Extractor backend (Kata 40v7)

Descriptive: change code and tests first, then this file. `registry.extractor("docbank", ...)` reads renditions of
versions the [docbank DocumentStore](docbank-document-store.md) retains. It uses the docbank HTTP API only and sends no
document bytes: the version is already in the bank.

## Configuration

Connection settings are those of the document store (`config/docbank.local.json`: `url`, `api_key_file`; arguments
`url`, `api_key`, `api_key_file` override). Two more optional fields: `extraction_profile` (or `profile=`), the name of
the daemon's processing profile, which is required (the daemon lists its profiles at `GET /api/v1/processing/profiles`),
and `extraction_layout` (or `layout=`), `docbank` (default) or `local`. Nothing in the repository names a daemon or a
profile. `registry.extractor("local")` stays the default everywhere; no caller switches backend.

## Port mapping

- **Port gap.** `payload`, `lifecycle` and `reader_version` were never on `ports.Extractor`, yet intake called them. They
  are the catalog lifecycle of the local readers, so they moved behind `registry.local_extraction()` (the local
  adapter) and the port docstring says so. Structural only.
- **extract.** Checks that `content` is the retained version (`version-mismatch` otherwise), asks for the rendition of
  `(node, version, profile)` with `POST /api/v1/renditions/select`, and, when none exists, plans and runs the profile
  (`/processing/plans`, `/processing/jobs`). The bytes are checked against the daemon's size, hash and digest trailer
  and the envelope's own `body_sha256` and source hash before use. `Rendition.sha256` hashes the canonical payload, as
  in the local backend. `text` is the sanitized Markdown body; `pages` are the page units of the envelope's navigation.
- **Consent.** A profile that needs processing consent fails `consent-required`; an operator grants it once
  (`docbank processing build --consent`). The backend never grants consent. It does not restrict the plan's trust
  boundary: choosing the profile is the operator's choice of where documents go, and docbank's consent already
  discloses each flow's boundary, endpoint and deployment, so a consented profile that reaches an operator-run service
  (for example a Docling Serve) is used. A source the daemon will not read keeps its reason as the code (`malformed-input`, `unsupported-media-type`, `empty-source`).
- **Media type.** The document store now names a file's media type from its extension when it uploads
  (`media_type`), because a docbank plan refuses `application/octet-stream` (`unsupported_media_type`). A `.doc` that holds
  a MIME archive is `multipart/related`. Json, csv and yaml/yml go as `application/json`, `text/csv` and `application/yaml`.
- **Confidence reasons.** `converted_format` -> `converted-format`, `machine_ocr` -> `machine-ocr`, `partial_ocr_failure`
  or a `partial` rendition -> `incomplete-rendition` (the low-confidence reason for pages that could not be read).
  `degraded_provenance` and `external_references_blocked` add none. A PDF text layer carries no docbank warning, so it is
  labelled `converted-format` as in the local backend. A rendition is a `Rendition` whose reasons come from
  `confidence.label`, so the codes cannot drift.
- **Engine identity.** The fingerprint of the configured processing profile (it covers the rendition provider and every
  policy value), so a changed reader is a changed engine. It is not the local extractor hash; the two never compare equal.
- **capabilities and available.** `GET /api/v1/formats/capabilities` (`format-coverage/v1`; an older daemon is
  `daemon-upgrade-required`). A format is claimed (`retain`, `text`, and `pages` for PDF) only when its `text` state is
  `qualified`. Any other state is the `available` code: `docbank-text-unsupported`, `-unqualified`, `-not-applicable` or
  `-unknown` (a format with no catalog row, such as `gemini-txt`), and `docbank-profile-unavailable` when the daemon does
  not list the profile. `detect` and `metadata` are not claimed: docbank detects when it ingests bytes and has no detect
  call for loose bytes, so `detect` only names the format an extension implies.

## What a daemon reads today

With the readers of docbank's built-in `local-text` profile (plain, EML, MHTML, EPUB, PDF text layer, sandboxed Office),
the coverage snapshot qualifies `text` for MHTML and PDF among the twelve Librarian formats. The other ten report
`unsupported` (docx, odt, rtf, xlsx, pptx, vsdx, legacy Office, image, text) or have no catalog row (`gemini-txt`).
So with `layout = docbank`, ten of twelve formats are unavailable and each says why; this backend does not pretend
otherwise. Its scanned-PDF reading is a text-layer read: an image-only PDF is `partial` with an empty body and
`incomplete-rendition`, where the local backend runs per-page OCR.

## Docling

docbank's `document/docling` provider is only a client of an operator-run Docling Serve. At trust boundary
`operator_network` it needs no hosted egress when pointed at a loopback Docling Serve (every allowed CIDR must be
loopback, private or shared), but nothing in docbank provisions or starts one, and it admits PDF, PPTX, XLSX, text,
Markdown, PNG and JPEG (DOCX stays ineligible). The daemon has no OCR of its own. So the local Docling worker stays
behind this port for PDF layout, tables and scans: `layout = local` sends `pdf` and `image` to the local backend
(availability, engine identity, extraction, text and pages) and everything else to docbank. The docbank fork task "local
Docling provider" (docbank#act4) tracks provisioning a loopback Docling so this setting can go.

## Tests and eval

`tests/test_substrate_docbank_extractor.py`: the shared `ExtractorContract` against a scratch API-only daemon (loopback,
synthetic bytes, `tests/docbank_daemon.py`), once with `layout = docbank` and once with `layout = local`; each of the twelve
formats is claimed and exercised or skipped for the docbank coverage state that explains it. Mapping, consent,
eligibility and configuration cases run against a canned daemon. The daemon runs the `local-text` readers as a plain
rendition profile (`docbank_daemon.RENDITION_CONFIG`), because the built-in profile downloads an embedding server. The
tests skip with a reason when no docbank binary is available. `tests/docbank_extractor_eval.py` is the committed
before/after eval: per format, success, normalized-text equivalence with the local backend, confidence-reason agreement,
engine identity and extraction time p50/p95 over a synthetic multi-format corpus. The local PDF, image and legacy Office
reads run on the unit-test stand-ins for the unprovisioned runtimes, so for those the text is not compared.
