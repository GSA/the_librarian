# Docbank DocumentStore backend (Kata 34vb)

Descriptive: change code and tests first, then this file. The one ingest path is Collector drop -> Librarian
intake (catalog receipt) -> `DocumentStore(docbank).put` -> docbank, with every version bound in
`substrate_identity_map` ([identity map](substrate-identity-map.md)). The backend uses the docbank HTTP API only.

## Configuration

`registry.document_store("docbank", root=...)` reads the instance's ignored `config/docbank.local.json`
(`url`, `api_key_file`, optional `vault_root`, default `/librarian`); arguments (`url`, `api_key`,
`api_key_file`, `vault_root`) override it and are never replaced by the file: an empty or invalid explicit value is
`backend-config`. The key file is a regular file readable only by its owner, relative
to the instance root or absolute. A plain `http` URL is accepted only for a loopback host. The constructor calls
`GET /api/v1/restrictions` and refuses to start unless `intake_api_only` is true (`intake-not-api-only`). No URL or key is in
the repository. Failures are `DocumentStoreFailure` with `backend-config` (also a malformed URL or port, an unusable key or a vault root that is not a normalised absolute path), `backend-unavailable`,
`backend-refused` and the shared codes; messages hold the HTTP status and docbank's problem code, never its
detail text or bytes. Evidence: `tests/test_substrate_docbank_document_store.py` (`DocbankSpecifics`,
`ConfigTests`); the contract tests run against a scratch daemon (`tests/docbank_daemon.py`) and skip with a
reason when `DOCBANK_BIN`/`docbank` is absent.

## Backend choice

`config/substrate.local.json` (ignored, per instance) holds `{"backend": "local" | "docbank"}` and, only with
`docbank`, at most one `local_capabilities` entry naming a port (`backup`, `document_store`, `extractor`,
`retriever`) that stays `local`: the single per-capability exception. No file means every port is `local`, so nothing
changes until an owner writes it. `registry.configured(port, root)` answers the backend name; anything malformed is a
`ValueError`, never a guess. `tools.context_index.cli` (`search`, `get`, `get-many`, `outline`),
`tools.context_index.integrity audit`, `tools.backups` and `tools.instance_backup` read it. Flipping is that one edit;
removing the file is the rollback. The docbank connection settings stay in `config/docbank.local.json`.

Intake (`submit-file`, drop scan, cohort) still registers a catalog receipt locally and ingests through the one path
drop -> `FileIntake` -> `DocumentStore.put` -> identity-map bind; the extractor `local` backend also stays the one that
prepares and registers renditions in the catalog (`registry.local_extraction`). The setting chooses what serves reads,
integrity and backups.

## Daemon upgrade requirement

The backend needs a docbank build with `GET /api/v1/restrictions` and the `[intake] api_only = true` setting
(docbank PR 26, which replaced `[substrate]` and `GET /api/v1/substrate`) plus the upload provenance header and
`GET /api/v1/provenance/versions` (docbank PR 16). Against an older daemon (no `/api/v1/restrictions`) the
constructor fails with `daemon-upgrade-required`; an operator must replace `[substrate] enabled = true` in the
vault's `config.toml` with `[intake] api_only = true` and restart. The Librarian path stays `/librarian` (set
`vault_root` in `config/docbank.local.json` to change it) and the provenance fact format
(`collector.receipt/v1` or `librarian.receipt/v1`) is unchanged; docbank's own guide now words it
source-neutrally and the daemon treats `source_kind` as an opaque string.

## Port mapping

- **Nodes.** One node per upstream item: its directory is derived from the join origin key
  (`collector:<upstream_key>` or `receipt:<receipt id>`), so equal bytes from two origins are two nodes. A
  `Version` is a docbank content version; the document ID is the node ID.
- **First put of an origin (concurrency).** The origin's directory is claimed with an exclusive
  `POST /api/v1/path/mkdir` (docbank answers `exists` to every other writer), then the file is uploaded into it by
  directory ID, so two simultaneous first puts cannot create a suffixed duplicate node: the loser waits for the winner's
  file (or, when the winner releases its claim, claims the directory afresh; nothing is ever uploaded to a trashed
  claim) and writes its own receipt as a later version of the same node (same bytes under another receipt are still their
  own version; a retry of the same receipt converges). A writer that fails after claiming trashes its empty claim.
  **API limitation:** docbank has no lease or lock, so an *abandoned* claim (a writer died between the mkdir and the
  upload) is taken over after 30 seconds, and two simultaneous takeovers of one abandoned claim are not serialised by
  the API; a put that finds a fresh claim without a file after 10 seconds fails `backend-unavailable` and is safe to
  retry. The receipt and origin identity of a put are validated against the catalog pin before any write
  (`invalid-provenance`, which includes a `collector:` origin whose suffix is not a well formed upstream key even
  without an `upstream_key`). With an `artifact_id` already bound, a put under another origin or collector receipt, or
  as the successor of a version other than the one it is bound under, is `binding-refused` before any upload, so no
  bytes are orphaned in the bank and a later rebind stays unambiguous. A retry of a bound artifact (with or without
  `supersedes`) returns its bound version and writes nothing; if the bound handle is no longer a live version holding
  those bytes it is `binding-refused` (rebind first) instead of uploading a second copy.
- **put.** Only an original can be put (`artifact_id` must pin an original; a rendition shares its original's receipt
  and would collide with it, so renditions stay local: `invalid-provenance`). Each put re-reads the node and decides
  again after a lost race (HTTP 412), so a competing successor is refused, never appended after. A `supersedes` version that already has a successor in
  the same node or by a cross-document link accepts only the exact retry of that successor: any other put is
  `supersession-refused` with no write. An explicit
  `supersedes` is refused as `supersession-refused` when it would return the version itself or an ancestor, and a
  trashed node or one outside the vault root is `unknown-document`. A retry of a receipt the node already holds (found by the bound artifact, else the receipt lookup) returns
  that version even after newer versions exist; a receipt that would hold other bytes is `receipt-conflict`.
  Unchanged bytes under a new receipt are a new version of the node, so each receipt keeps its own version. Checks the digest, then (with `artifact_id`) the catalog pin before any byte is sent. First version:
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
  `PUT /nodes/{id}/superseded-by/{successor}` for the newest version of the old node, naming the exact successor
  version, which is stored in the link's note (`docbank-link:<old version>:<new version>`), so the link keeps pointing at those exact versions when either
  document gains later ones (a link made outside this backend has no pinned note and attaches to the newest version); the retry reports it, and another version of that document is
  `supersession-refused`; idempotent (a concurrent identical call converges; a target trashed between the reads and the write is
  `unknown-version`); a replacement that is trashed or outside the root is not a replacement; a cycle, a self-link or a second successor is `supersession-refused`. `identity_map.propagate_supersession` uses it.
- **verify_integrity / audit_integrity.** `POST /nodes/{id}/verify` for a node's head; the audit lists every live
  document under the vault root, verifies each node's head, reads and hashes every older version, and with an
  instance root checks every bound blob against the catalog pin. A file named exactly like the root is not listed as
  a document of it; a node trashed or moved out between listing and checking is reported `missing`, never clean; when a
  concurrent append moves the head, every listed version is hashed. Each version is counted once and a damaged bound
  version is reported once, with its catalog record. Every direct read, `versions`, verification, link and bound
  audit applies the same live, in-root scope: a trashed or foreign document is `unknown-version`/`unknown-document`
  (a bound one is `missing` in the audit and not a rebind candidate).
- **changes.** `GET /api/v1/changes`; directory, trashed and out-of-root nodes are skipped (an empty or non-string cursor is `cursor-expired`, never a restart); a node that gained a version
  reports its whole chain; a rejected cursor is `cursor-expired`. **Known gap:** docbank writes no change event
  for a node-level supersession (checked on a scratch daemon), so linking two existing documents is not in the
  feed. The catalog stays the source of truth: `identity_map.propagate_supersession` is idempotent and re-runs on
  bind and rebind, and a consumer resyncs supersession from `versions()`. A feed event needs a docbank change.
- **Rebind.** `rebind_candidates()` (live, in-root nodes only) finds what a wiped or re-seeded bank holds for each docbank binding by
  `GET /api/v1/provenance/versions` (receipt lookup), and `identity_map.rebind` updates the handles only. Each
  candidate carries its `artifact_id`, so two receipts of one unchanged item (same bytes and origin key) rebind
  without ambiguity.

## Port gaps

`submit_file` and `stage_files` are not `DocumentStore` methods: a bank has no ledger or descriptor. They are the
`ports.FileIntake` protocol, obtained with `registry.file_intake(root)` (the local backend); `cli submit-file` and
the cohort path use it. Every factory is now `registry.<port>(name, *, root=...)`.

## Eval

The one-off backend and review-finding evals (a synthetic Collector drop bound on each backend; exact successor,
rendition collision, explicit `supersedes`, audit of history, trashed and out-of-root nodes, malformed configuration)
were retired with the migration (Kata wyj4); their numbers are in the original pull requests, and the behavior they
measured is covered by `tests/test_substrate_docbank_*.py` and the shared contracts.
