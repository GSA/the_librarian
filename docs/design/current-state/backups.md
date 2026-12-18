## 4. Backups

- Catalog, review-event, claim-correction and agent-learning writes take a verified `daily` snapshot before the
  commit only when the store has no snapshot for the current UTC day whose receipt is
  well formed, names this store and database, and whose file size equals the receipt's `bytes`;
  the per-write gate never reads the snapshot body, so it does not detect same-size
  corruption or tampering (the SHA-256 and validator are checked when the snapshot is taken,
  before retention deletes anything, and by `restore`/audit); an
  idempotent retry takes none, post-write snapshots are not taken, and
  `init`, `backup` and restore keep their own snapshots. Snapshots, receipts and
  `.partial` files older than `backup_retention_days` (default 7, minimum 1) are
  removed after the new snapshot verifies; nothing is deleted unless a verified
  snapshot remains in the window; a retention failure never fails the write.
  `python3 -m tools.backups status` and `prune` cover the catalog, the review events and (when it
  exist) the claim corrections, agent learnings, agent contradictions and document validity (`--store catalog|review-events|claim-corrections|agent-learnings|agent-contradictions|document-validity|all`);
  `prune` is a dry run unless `--apply`. The claim-correction and agent-learning stores follow the same rules as the review events:
  `tools.review_events.corrections` has `backup`, `verify-backup` and `restore`, `backup_inventory` and
  `prune`, and `python -m tools.store_audit` replays it and checks its newest backup.
- **What counts as verified for retention (Kata 6jwh).** Only a snapshot whose whole history was
  replayed counts. The review-event and claim-correction daily snapshots are taken from a copy that is
  replayed on the spot, so the new one counts without another read. The catalog's daily snapshot is the
  serialized image of a transaction whose head was validated by a receipt (Kata 91h5), which is a head
  check and not a replay, so a corruption the identity check cannot see (an edit that restores the file
  identity, or silent media corruption) would be copied into every new day's snapshot. The catalog
  therefore does **not** count the new snapshot as verified. Retention replays catalog snapshots
  (newest first, `verify_backup` with the default `replay=True`) only when one is old enough to delete,
  and deletes nothing unless a replayed snapshot remains in the window, so a stretch of days with a
  silently corrupt head never ages out the last clean snapshot; the retention report says `refused`
  until a clean snapshot is inside the window, and `store_audit` reports the newest snapshot. The cost
  is one full catalog replay under the writer lock on the first write after the oldest snapshot ages
  out, which is once per UTC day in steady state (the write itself and taking the snapshot still replay nothing). The
  alternative, replaying every new snapshot, would restore the pre-91h5 cost on every day's first
  write. The fresh snapshot is still checked against its receipt (fields, size, SHA-256, state) before
  anything is deleted.
- **Loss window.** Between snapshots recovery relies on `synchronous=FULL` (`tests/test_store_durability.py`) and
  the hash-chained history: the worst case restores the day's first snapshot and
  replays that day's requests by their original request ids. This is a deliberate
  trade against per-write snapshots, which in one measured cohort produced 5,815
  backups (35 GB) for a 12.7 MB catalog.
- On the first write of a UTC day the snapshot is the serialized image of the
  transaction that was just fully inspected, written, fsynced, re-read and refused
  unless its hash equals the image (`tools/catalog/backups.py`, "Backup bytes mismatch").
  Fresh verification checks fields, size, SHA-256 and receipt state instead of a
  third replay, as the gate before any deletion; it does not make the snapshot count as
  verified for retention (above); every snapshot that is counted has been fully replayed.
- Evidence: `tests/test_backups.py` (daily gate reads no snapshot body, truncated or
  malformed/foreign-receipt snapshots do not count, a same-size corrupt snapshot passes the gate
  but fails `verify_backup`, window pruning, never deleting the only verified
  snapshot, dry-run default, protected snapshots, restore, review events follow
  the same rule; `test_a_head_only_checked_daily_snapshot_never_displaces_a_fully_verified_one` is
  the corruption-then-retention scenario for the catalog),
  `tests/test_corrections_backups.py` (the claim-correction store: daily snapshot, retention,
  corruption-then-retention, prune, `tools.backups` CLI, `synchronous=FULL` at init),
  `tests/test_catalog_daily_snapshot.py`.
- Not covered: offsite copies, scheduled backups, snapshots of the intake ledger
  and the rebuildable index by `tools.backups` (the instance backup below covers the ledger).
- **Instance backup (Kata t09t).** `python -m tools.instance_backup` (`create`, `verify`, `inspect`) writes one
  portable `<output>.tar.gz` with a `.sha256` file and a body-free `.manifest.json` (all `0600`; output must be
  outside the instance, new, and below no symlink). Stores come first: the catalog, review events, claim
  corrections, agent learnings, agent contradictions and document validity (when initialized) through their own `backup` and verification, and the intake ledger through
  `Connection.backup` under the ledger writer lock followed by `integrity_check` and `foreign_key_check`;
  live databases, journals and locks are never read as files. They are taken one after another, so the
  manifest records each store's revision rather than claiming one instant. Then every retained file is
  streamed once, hashed from the bytes written (a size or mtime change while read refuses the backup):
  `config/*.local.json`, the selection manifest, `.local/instance.json`, the policy's markdown and original
  roots, `human-dropbox/`, the extractions home, `<intake home>/findings` and `<intake home>/archives` with
  `members/`. The layout follows the instance's `storage_roots`, not fixed paths. Left out and counted:
  `.venv*` and `__pycache__` directories, credential files by well-known name, upload partials, locks,
  journals, extraction `work/`, the stores' `backups/` directories, the derived index, symlinks and
  special files (a symlink inside `archives/` makes `archive_deletion_safe` false).
  The tar begins with `.instance-backup/stores.json` (layout and store descriptors) and ends with
  `files.jsonl` (path, section, SHA-256, size of every file) and `manifest.json`; members sit at their live
  relative paths, directories `0700`, files `0600`. `create` reads the archive back through the `verify`
  checks before publishing it. `verify` is streaming and read-only: tarball SHA-256 against the sidecar,
  the sidecar manifest against the embedded one, entry names (no empty, `.` or `..` parts, backslash, NUL or
  absolute names), types (regular files and directories only, so no symlink, hard link, device or fifo),
  modes (no setuid, group or other bits), duplicates, every file's hash against `files.jsonl`, each store
  snapshot's hash, `integrity_check`, application id, store id and revision, then the two flags recomputed
  from the archive: `searchable_restore_ready` (catalog and review events present; every selected document and
  rendition in the selection manifest present with the recorded hash; every present retained file the
  catalog snapshot pins for the selected receipts present with its pinned hash and size) and
  `archive_deletion_safe` (every `extracted` member of every non-refused expansion manifest present at
  `archives/<sha>/members/<path>` with the manifest's hash and size, no `pre-expanded` members that live
  outside the instance, no unreadable expansion manifest, no archive symlink). `--exclude-archive-members`
  is recorded in the manifest and leaves `archive_deletion_safe` false whenever an expansion has members.
  Not covered: a backup is not a consistent cut across stores while writers run; secret detection is by file
  name only; `verify` does not replay a store's whole history (run `store_audit` on the restored instance,
  which the restore runbook does). The ledger is bound to its host path, so a restored instance needs
  `tools.initialize --relocate` before the audit. Evidence: `tests/test_instance_backup.py` (`CreateTests`,
  `ReadinessTests`, `VerifyTests` for hostile entries, tampered hashes, forged flags and wrong snapshots, and
  `RoundTripTests::test_a_backup_restores_into_a_new_path_and_is_searchable`: extract into a fresh toolkit
  copy, `context_index build`, `initialize --relocate`, `store_audit`, `integrity audit`, `search`).

### Substrate ports and the local Backup backend (Kata abte; umbrella 5zyd)

- **Ports.** `tools/substrate/` declares the seams between The Librarian's own scope (qualification,
  selection, confidence, corrections, ontology, the curated MCP contract) and the machinery it shares with
  document-bank style stores. `ports.py` has four runtime-checkable `typing.Protocol`s: `DocumentStore`
  (put, versions, read, supersede, verify integrity, change feed), `Extractor` (capabilities per format,
  extract), `Retriever` (search, get, a separate lexical-only `absence`) and `Backup`. `values.py` has the
  frozen value types they exchange (`Document`, `Version`, `Rendition`, `SearchHit`, `ChangePage`), modeled
  on node / content-version / rendition but owned here. `errors.py` has one `SubstrateFailure` (a short
  body-free `code`) and `BackupFailure`. `registry.py` names backends (`registry.backup("local")`; an
  unknown name raises `ValueError`).
- **Implemented ports.** `Backup` (this section), `DocumentStore` and `Extractor` (next sections) have a `local`
  backend, and `Retriever` has one ([retriever-port.md](../retriever-port.md)).
- **Local Backup backend.** `tools/substrate/local_backup.py` (`LocalBackup`, name `local`) wraps the existing
  code without changing it: `create`, `verify` and `inspect` call `tools.instance_backup`
  (an `InstanceBackupError` becomes a `BackupFailure` with the same `code` and the original as `__cause__`);
  `inventory` and `prune(store=..., apply=...)` call each initialized store's own `backup_inventory` and
  `prune`, so `tools.backups` keeps per-store retention, verification and the optional-store rule
  (claim corrections and agent learnings are skipped until initialized). An unknown `store` raises
  `BackupFailure("unknown-store")`. The per-store snapshot mechanics (`daily_snapshot`, `prune`, receipts) stay
  in `tools/backups.py` and the stores.
- **Callers.** `python -m tools.backups` (`status`, `prune`) and `python -m tools.instance_backup`
  (`create`, `verify`, `inspect`) reach the backend through `registry.backup("local")`. Their arguments, JSON output,
  exit codes and error text are unchanged. Stores still call `tools.backups.daily_snapshot` directly on the write path;
  that is internal to the local backend and is not part of the port.
- **No storage change.** No schema, receipt or archive format changed; the schema snapshots are untouched.
- **Contract tests.** `tests/substrate_contract.py` has `SubstrateContract` (temporary-workspace plumbing) and
  `BackupContract`, mixins a backend's test module combines with `unittest.TestCase` and completes with
  `make_backend`, `prepare_instance` and `corrupt`. They check: a created backup verifies and lists its stores;
  `inspect` does not claim verification; a damaged backup raises `BackupFailure`; `create` never replaces a
  backup and refuses an output inside the instance; `inventory` lists every initialized store; `prune` changes
  nothing unless applied and honors `store`. A new backend subclasses it the same way.
  Evidence: `tests/test_substrate_local_backup.py` (the local backend passes the contract; both command lines
  reach the port; error codes and text are preserved), `tests/test_substrate_ports.py` (the four ports and the
  value types are declared; `backup` and `retriever` have backends), and the existing `tests/test_backups.py`,
  `tests/test_corrections_backups.py` and `tests/test_instance_backup.py`.
- **MCP toolkit check.** The `tools/substrate/` files are in `release-files.json` and in the MCP adapter's
  `TOOLKIT_FILES`, because `tools/backups.py` now imports `tools.substrate.errors`.

### Authority-store descriptor table (Kata dv2n)

- **One table.** `tools/stores.py` lists each authority store once (`AUTHORITY`, a tuple of `Store` rows): name,
  module, schema module and snapshot file, the `status` count key, `optional`, `init_by_default`, and how its
  snapshots verify. `tools.backups --store` choices, the local backup backend, `tools.instance_backup` (store
  entries and application ids), `tools.store_audit`, `tools.initialize` and `tools.schemas.export_schemas` read it.
  The intake ledger and the derived index are not authority stores and stay where they were. A new authority store
  is one row plus its module.
- **Init split.** `init_by_default` is explicit: the catalog, review events, agent learnings and agent
  contradictions are created by `tools.initialize`; claim corrections and document validity appear on first use.
- **No behavior change.** The audit still reports a store whose location is unusable instead of skipping it, and
  an audit error stays distinct from an absent store. Evidence: `tests/test_stores.py`, `tests/test_store_audit.py`,
  `tests/test_backups.py`, `tests/test_instance_backup.py`, `tests/test_substrate_local_backup.py`,
  `tests/test_authority_store_upgrade_paths.py`. `tools/stores.py` is in `release-files.json` and the MCP
  `TOOLKIT_FILES` because `tools/backups.py` imports it.

### Shared review-store base (Kata kth2)

- **One base for all five authority stores.** `tools/review_events/sqlite_store.py` holds `SqliteStore`, the
  storage, hash-chain verification (`inspect_chain`), the whole append transaction (`append`, built on
  `prepare_append`, `idempotent_append` and `commit_batch`, with each store supplying only a `plan` callback)
  and CLI plumbing (`common_parser`, `add_write_options`, `add_paging`, `add_backup_commands`, `run_cli`) plus
  paging and receipt helpers (`check_page`, `page`, `write_receipt`) shared by the
  claim-correction, agent-learning, agent-contradiction, answer-card and document-validity stores, plus
  `registered`, `exact`, `locate_target` and `json_option`.
- **What stays per store.** Each of `corrections.py`, `learnings.py`, `contradictions.py`, `cards.py` and
  `validity.py` keeps its contract, DDL, `contract_hash`, domain record checks, `replay`, domain-specific
  `append` rules and subcommands. It builds one `STORE = SqliteStore(...)` and binds the same module-level names
  (`corrections.backup`, `learnings.restore`, `cards.read`, `validity.status`, ...) to the object's methods, so
  callers and tests are unchanged.
- **No format change.** Application ids, schema versions, DDL, store directories (`corrections/`, `learnings/`,
  `contradictions/`, `cards/`, `validity/` under the review-event home), database names, snapshot names and
  receipts (`backup_version` 1) are as before; refusal text names the store
  (`"<label> store is missing; run init first"`). `tools/review_events/sqlite_store.py` is in
  `release-files.json` and the MCP `TOOLKIT_FILES`.
- **Evidence.** `tests/test_sqlite_store.py` pins all five stores' `schema_sql()` to their pre-base SHA-256,
  the module surface, directory and database names, and an init, backup, verify and restore round trip with the
  receipt field set. The existing `tests/test_corrections*.py`, `test_learnings.py`, `test_contradictions.py`,
  `test_cards.py`, `test_validity.py`, `test_store_durability.py`, `test_store_busy.py` and
  `test_instance_backup.py` cover the behavior itself.

### DocumentStore port and the local backend (Kata 54rw; umbrella 5zyd)

- **Port.** `DocumentStore` (`tools/substrate/ports.py`): `put(bytes, expected_sha256, provenance) -> Version`,
  `versions(document_id)`, `get_version`, `read`, `mark_superseded`, `verify_integrity`,
  `changes(cursor, limit)` and `audit_integrity`. A refusal is a `DocumentStoreFailure` with a short code
  (`digest-mismatch`, `integrity-mismatch`, `supersession-refused`, `unknown-version`, `unknown-document`,
  `cursor-expired`, `invalid-provenance`, `ambiguous-chain`; a refusal that came from intake keeps the intake
  code, for example `submission_conflict`). `registry.document_store("local", root=root)` returns the backend (the `docbank` backend is in [its own doc](../docbank-document-store.md)); `submit_file` and `stage_files` are the separate `FileIntake` port (`registry.file_intake(root)`).
- **Local backend.** `tools/substrate/local_document_store.py` (`LocalDocumentStore`) adds no storage. `put`
  checks the digest first (nothing is staged on a mismatch), then calls `tools.intake.upload.submit`, so the
  retained file, its sidecar, the ledger stage and the catalog receipt are exactly what intake always wrote
  and the no-hand-edit rule is unchanged. A **version** is a catalog `A-upload-<submission>-original`
  artifact (its ID is the version ID; `sha256` and `size` are its pin). A **document** is the chain of
  versions linked by the catalog's `version-of` relationships; its ID is the first version's ID.
  `provenance` takes `submission_id`, `name`, `format`, `actor`, `reason` and optionally `supersedes` (a
  version ID: the new version corrects it, intake's `correction_of`) and `origin_*` fields.
- **Dedup and re-ingest.** The same document and bytes again return the same version and write nothing.
  A submission ID reused with other bytes is refused (`submission_conflict`). New bytes under a new
  submission ID with `supersedes` extend the chain; the same bytes under another name are a separate document.
- **Supersession.** The catalog's `version-of` link is the chain and it is written by `put(..., supersedes=)`.
  `mark_superseded` only confirms an existing link (idempotent, never writes) and refuses a cycle, a self-link,
  a version that already has another successor (checked by `put` under intake's upload lock, through
  `upload.submit(guard=)`, so two concurrent corrections cannot both commit), and versions of different documents. A version has at most one
  successor; two successors raise `ambiguous-chain`.
- **Integrity.** `read` re-hashes the retained file against the catalog pin (`context_index.integrity.read_verified`)
  and refuses changed, missing or unsafe bytes. `verify_integrity` returns `False` for those instead of
  raising. `audit_integrity` is `integrity.audit` unchanged (report shape, exit status, `--record`); with bound
  backend stores, `integrity.audit(stores=[...])` also reports their changed blobs ([substrate identity map](../substrate-identity-map.md)).
- **Change feed.** `changes(cursor)` lists original versions written after the cursor in catalog order, plus the
  version each one corrected (its `superseded_by` changed). The cursor is `<catalog store id>:<revision>:<ordinal>`.
  A cursor from another catalog, malformed, or at a position no write occupies (past the head, or between writes) raises `cursor-expired`; it never restarts from the
  beginning. Pages never repeat or skip a write.
- **Callers.** `intake submit-file`, the cohort receipt path (`cohort_ingest._process`, `_stage_receipts`) and
  `python -m tools.context_index.integrity audit` reach the backend through the port. Output, exit codes and
  stored bytes are unchanged. Intake's ledger, catalog, `file_identity` and `store_audit` stay where they were;
  the other readers of retained files (`upload.read_file`, `integrity.read_verified` by path) are local-backend
  internals and are not part of the port.
- **No storage change.** No schema, receipt or file layout changed; snapshots are untouched. `store_audit`
  and the full suite are the acceptance checks.
- **Contract tests.** `DocumentStoreContract` in `tests/substrate_contract.py` (synthetic bytes only) checks
  digest-mismatch rejection, dedup, re-ingest as a superseded chain, a move/rename, supersession rules,
  integrity-changed (via a `tamper` hook), unknown identifiers and the cursor rules. Evidence:
  `tests/test_substrate_local_document_store.py` (the contract plus local specifics and the three callers).

### Extractor port and the local backend (Kata haa0; umbrella 5zyd)

- **Port.** `Extractor` (`tools/substrate/ports.py`) has `capabilities()` (format -> the subset of `detect`,
  `retain`, `metadata`, `text`, `pages` it claims), `available(format)` (None, or the short code why it cannot
  run here: `needs-converter-runtime`, `needs-converter-sandbox`, `docling-not-provisioned`, `root-required`),
  `detect(content, name=)` (a `Detection`: the format, or a refusal code), `engine(format)`,
  `extract(version, content, format=, name=)` -> `Rendition`, and `text`, `pages`, `metadata` that read a
  rendition. `Rendition` carries the format, the engine identity (the extractor hash the extraction envelope
  already pins as `extractor.sha256`), the SHA-256 of its canonically encoded payload, the confidence reason
  codes (`converted-format` for office/RTF/PDF text layers, `machine-ocr` for OCR; computed by
  `confidence.for_rendition`, so they cannot drift) and the payload itself. A refusal raises
  `ExtractionFailure` whose `code` is the engine's own stable code (`container-invalid`, `needs-converter-runtime`,
  `extract-pixel-limit`, ...) or `unsupported-format`, `version-mismatch` (the bytes are not the retained
  version, so `retain` fails closed), `over-limit` or `root-required`.
- **Local backend.** `tools/substrate/local_extractor.py` (`LocalExtractor`, `registry.extractor("local",
  root=..., settings=...)`) routes to code that is unchanged: text, Gemini transcripts, MIME HTML and ODT to
  `tools/extraction/extract.py` and `mhtml.py`; Office packages, RTF and legacy binary Office to `convert.py`
  (stdlib worker; legacy files through the sandboxed LibreOffice of `office_runtime.py`); PDFs page by page
  (embedded text layer, per-page OCR fallback) to `pdf_pages.py` and images to `pdf_image.py` (pinned offline
  Docling). Claims: every format has `detect`, `retain` and `text`; `odt` adds `metadata` (document title and
  properties from `meta.xml`); `pdf` and `image` add `pages`. A claim exists only where a fixture exercises it.
- **Callers go through the port.** `cohort_ingest._format` (classification) calls `detect`; the parse-ahead
  job `cohort_ingest.preparse` calls `payload` (the payload alone, so a parse is not hashed twice) and the engine
  hash it remembers comes from `engine`; `docsync.suffix_of` calls `reader_version`; `adapters.extractor_for`
  calls `lifecycle`. `payload`, `reader_version` and `lifecycle` are methods of the local adapter
  (`registry.local_extraction()`), not port methods: the
  catalog lifecycle (`bundle`, `prepare`, `register_batch` in each module) still publishes renditions and
  registers them, and is not part of the port. Rendition files, run IDs, request names, ledger stages and
  dispositions are unchanged. The `docbank` backend is in [its own doc](../docbank-extractor.md).
- **Contract tests.** `tests/substrate_contract.py` has `ExtractorContract` and `Fixture`: a backend names one
  synthetic fixture per claimed format and the contract checks detection, the rendition's version binding, engine
  and reasons, text, pages and metadata (and their absence where not claimed), `retain` (altered bytes fail with
  `version-mismatch`), coded refusals and unsupported formats. A declared format without a fixture fails.
  Evidence: `tests/test_substrate_local_extractor.py` (the local backend passes the contract for all twelve
  formats, with stand-ins only for the pinned Docling runtime and LibreOffice; intake reaches the port; each
  format's lifecycle module and request-name suffix are unchanged), `tests/test_substrate_ports.py`, and the
  existing `test_convert.py`, `test_pdf_image.py`, `test_pdf_pages.py`, `test_mhtml.py`, `test_hostile_input.py`.
  Real-runtime accuracy is not claimed here; the fixture-qualified coverage matrix is Kata efa2.
