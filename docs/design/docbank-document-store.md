# Docbank DocumentStore backend (Kata 34vb)

Descriptive: change code and tests first, then this file. The one ingest path is Collector drop -> Librarian
intake (catalog receipt) -> `DocumentStore(docbank).put` -> docbank, with every version bound in
`substrate_identity_map` ([identity map](substrate-identity-map.md)). The backend uses the docbank HTTP API only.

## Configuration

`registry.document_store("docbank", root=...)` reads the instance's ignored `config/docbank.local.json`
(`url`, `api_key_file`, optional `vault_root`, default `/librarian`); arguments (`url`, `api_key`,
`api_key_file`, `vault_root`) override it. The key file is a regular file readable only by its owner, relative
to the instance root or absolute. A plain `http` URL is accepted only for a loopback host. The constructor calls
`GET /api/v1/substrate` and refuses to start (`substrate-disabled`) unless `enabled` is true. No URL or key is in
the repository. Failures are `DocumentStoreFailure` with `backend-config`, `backend-unavailable`,
`backend-refused` and the shared codes; messages hold the HTTP status and docbank's problem code, never its
detail text or bytes. Evidence: `tests/test_substrate_docbank_document_store.py` (`DocbankSpecifics`,
`ConfigTests`); the contract tests run against a scratch daemon (`tests/docbank_daemon.py`) and skip with a
reason when `DOCBANK_BIN`/`docbank` is absent.

## Port mapping

- **Nodes.** One node per upstream item: its directory is derived from the join origin key
  (`collector:<upstream_key>` or `receipt:<receipt id>`), so equal bytes from two origins are two nodes. A
  `Version` is a docbank content version; the document ID is the node ID.
- **put.** Checks the digest, then (with `artifact_id`) the catalog pin before any byte is sent. First version:
  `POST /api/v1/uploads` with `X-Docbank-Blob-Hash`/`Size`. A new upstream version (or `supersedes`):
  `PUT /api/v1/nodes/{id}/content` on the same node. Same bytes as the head converge on the node. Both calls carry
  `X-Docbank-Provenance` (docbank#c9n0): `source_kind = collector.receipt/v1`, `source_description =
  collector_receipt_id`, `original_path = origin locator`; without a Collector receipt the kind is
  `librarian.receipt/v1` and the description the Librarian receipt ID. With `artifact_id`, the version is bound in
  the catalog (`identity_map.bind`), which refuses a blob hash that is not the pin.
- **read.** `GET /api/v1/versions/{id}/content`; the bytes must equal `X-Docbank-Blob-Hash`, the size, the
  version header and the `Content-Digest` trailer, else `integrity-mismatch`. A blob docbank cannot open is also
  `integrity-mismatch`.
- **versions / get_version.** `GET /nodes/{id}/versions` (oldest first); a version's `superseded_by` is the next
  version of its node, or for the newest one the head of the node that replaced it.
- **mark_superseded.** Same node: confirms the next version. Different nodes:
  `PUT /nodes/{id}/superseded-by/{successor}` for the newest version of the old node; idempotent; a cycle, a
  self-link or a second successor is `supersession-refused`. `identity_map.propagate_supersession` uses it.
- **verify_integrity / audit_integrity.** `POST /nodes/{id}/verify`; the audit lists every document under the vault
  root and, with an instance root, every bound blob against the catalog pin.
- **changes.** `GET /api/v1/changes`; directory and derivative events are skipped; a rejected cursor is
  `cursor-expired`.
- **Rebind.** `rebind_candidates()` finds what a wiped or re-seeded bank holds for each docbank binding by
  `GET /api/v1/provenance/versions` (receipt lookup), and `identity_map.rebind` updates the handles only.

## Port gaps

`submit_file` and `stage_files` are not `DocumentStore` methods: a bank has no ledger or descriptor. They are the
`ports.FileIntake` protocol, obtained with `registry.file_intake(root)` (the local backend); `cli submit-file` and
the cohort path use it. Every factory is now `registry.<port>(name, *, root=...)`.

## Eval

`python -m tests.docbank_backend_eval` (gate: `tests/test_docbank_backend_eval.py`) ingests a synthetic Collector
drop (several origins, re-collected versions, identical bytes from two origins) and reports, per backend, versions
bound with a hash equal to the catalog pin, mismatches, receipts recoverable from the bank alone, and throughput.
Before/after numbers are in the pull request.
