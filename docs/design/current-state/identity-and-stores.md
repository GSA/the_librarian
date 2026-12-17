## 1. Identity and stores

- **Names.** Checkout `the_librarian`, distribution `the-librarian-mcp`, module
  `the_librarian_mcp`, commands `librarian-mcp`, `librarian-preflight`,
  `librarian-audit`, MCP server name `the-librarian`. The earlier
  `qualified-context-*` names have no aliases. Evidence:
  `tools/context-mcp/pyproject.toml`; `tests/test_documentation.py::test_librarian_identity_and_role_documents_are_packaged`.
- **Three kinds of store**, all SQLite under a per-instance data root:

  | Kind | Stores | Rule of thumb |
  |---|---|---|
  | Authority | Catalog (`LCAT`, hash-chained immutable revisions, ABORT triggers on update/delete); review events (`LREV`, append-only hash chain with corrections, schema `contract_hash`); claim corrections (`LRCO`, optional, hash-chained records and batches, ABORT triggers, `synchronous=FULL`); agent learnings (`LRLG`, same pattern, low-confidence agent notes, never source authority); agent contradictions (`LRCD`, same pattern, unverified reports against a quoted claim, never source authority); document validity (`LRVY`, same pattern, declared effective windows and successors per receipt) | Cannot be recomputed. Never rebuilt as an upgrade or recovery step (`tests/test_authority_store_upgrade_paths.py`). |
  | Operational | Intake ledger (`LINT`, exact request bytes, stages, attempts, replays; `synchronous=FULL`, rollback journal) | Private work intent. Cannot reconstruct authority. |
  | Derived | FTS5 context index (`LCTX`) with engine fingerprint, manifest hash, policy hash, audience and a logical corpus root | Rebuildable; readers serve the published snapshot, and a whole-index change refuses reads (see [snapshot reads](../published-snapshot-reads.md)). |

  Evidence: `tests/test_workspace.py::test_new_application_ids_and_superseded_refusal`
  (superseded `FCAT`/`FREV`/`FCTX` identities refuse with a migration message),
  `::test_initialize_refuses_an_unmigrated_legacy_index`,
  `tests/test_catalog_inspect_equivalence.py` (about 100 tamperings of catalog
  rows, triggers, metadata and application id refuse),
  `tests/test_workspace.py::test_native_review_correction_retry_and_restore`
  (`DELETE FROM events` aborts), `tests/test_intake.py::test_wrong_identity_modes_and_missing_store_refuse`,
  `tests/test_workspace.py::test_stale_content_detected` and `::test_clean_copy_and_policy_freshness`.
  The review-event `contract_hash` refusal is pinned by
  `tests/test_review_event_contract.py`: an out-of-band edit of the stored hash
  and a change to the installed schema each make `status`, `audit`, `append`,
  `backup` and the reader refuse with the explicit-migration message and leave
  the file unchanged, including when the edit preserves inode, size and mtime
  (so a validation cache keyed on file identity cannot bypass it). After a
  schema change, snapshots taken under the old contract also refuse in
  `verified_snapshot` and `restore`; an edit of only the live store's hash does
  not invalidate earlier snapshots (not tested as a recovery path). `init`
  never overwrites, so the tested way forward is an empty re-initialization
  beside the refused store. A catalog with only part of the identity map is refused the same way.
  `tests/test_authority_store_upgrade_paths.py` builds populated catalog and
  review-event stores in temporary release copies, bumps `user_version` or
  changes the contract marker (catalog `contract_version`, review-event
  `contract_hash`), and asserts that `initialize` (plain, `--relocate`,
  `--migrate-storage`, `--recover-migration` with and without an interrupted
  migration), each store CLI (`init`, `status`, `audit`, `backup`, `restore`,
  `query`/`export`, `submit`/`append`, `get`), the context-index catalog
  command and the review-event reader refuse and leave every file of the
  instance byte-identical. `init` refuses an existing store before opening it;
  an interrupted-migration recovery rolls store files back to their old location before it refuses, keeps its journal and leaves the database bytes unchanged (it never repairs a store); the
  intake progress view reports the catalog as unavailable; and a derived-index
  build never rewrites an authority store.
  Durability: every write connection the catalog, review-event and intake stores
  open (init, write, backup-init, intake `locked` and `relocate`) runs with
  `synchronous=FULL` on a rollback journal (`journal_mode=delete`), pinned by
  `tests/test_store_durability.py` (Kata 0dz3). `synchronous` is per connection and
  not stored in the file, so the tests read it on each connection that executed a
  write, after starting it at `OFF`; weakening or dropping any of the seven pragma
  sites fails them. `Connection.backup` copy targets are not covered: they are
  fsynced and hash-verified before use rather than relying on the pragma.
  The file-level primitives the stores share live in `tools/durable.py`: directory
  and file fsync, exclusive 0600 creation (`reserve`, `write_new_private`) and
  chunked SHA-256, each opened `O_NOFOLLOW` (`tests/test_durable.py`). Each store
  still applies its own path rule and error type first (catalog `safe_path` also
  refuses `..`; catalog modes must be exactly 0700/0600, review-event modes must
  only deny group and other) and keeps its own `connect`, `private_directory`,
  `private_file` and `writer_lock`, whose wait, timeout and journal semantics
  differ. `tools/policy.py` keeps its own directory fsync because its bytes are
  part of the policy and extraction fingerprints.
- **Upgrade behavior.** Code never migrates an authority store implicitly: a
  store whose application id, `user_version`, `contract_version` or
  `contract_hash` differs from the installed contract refuses with an
  explicit-migration message. The one exception is the catalog's substrate identity map, which an older catalog
  gains on the first bind and which verifies unchanged until then ([substrate identity map](../substrate-identity-map.md)).
  The derived index is assumed to need a rebuild
  after any code change, because its fingerprint covers the reader modules
  (`context_index.py`, `packets.py`, `renditions.py`, `qualification.py`,
  `compact_records.py`) and policy module bytes (`context_index.engine_fingerprint`,
  `tests/test_workspace.py::test_qualification_code_is_bound_into_engine_fingerprint`).
  Schema snapshots in `tools/schemas/*.sql` are not backups.
- **Store locations** are instance configuration (`storage_roots` in
  `config/policy*.json`), recorded with instance and store ids in
  `.local/instance.json`. `tools/initialize.py --migrate-storage` /
  `--recover-migration` move populated stores transactionally;
  `--relocate` rebinds the intake ledger root after a host-path move. The index
  binds a *logical* root (instance id, store ids, storage roots), so moving the
  instance directory keeps it fresh while substituting another instance's
  database file is refused. Evidence:
  `tests/test_workspace.py::test_portable_roots_relocation_substitution_and_migration_recovery`
  and `::test_portable_roots_edge_cases_and_instance_policy_propagation`.
- **Instance-root validation is memoized per process (Kata ck02).**
  `policy.validate_instance_roots` (policy read, symlink and ambiguity checks,
  binding read, authority-store id probes) used to run on every
  `store.locations`. A success is now cached per root and reused while the
  in-process settings and the stat identity (dev, ino, size, mtime, ctime, mode,
  or absence) of the migration lock, policy files, instance binding, every
  storage-root component and the three store files are unchanged; otherwise it
  revalidates in full. Failures are never cached, and callers get a copy. Not
  covered: a store file replaced with identical stat fields. Evidence:
  `tests/test_instance_root_cache.py` (no store reopen on repeat calls; a
  migration lock, changed storage roots, substituted store and symlinked root
  each still refused after a cached success).
- **Policy and path-safety checks are reused within an ingest chunk (Kata ajmk).**
  `tools/validation_scope.py` opens a thread-local scope around the chunk loop of
  `cohort_ingest._process_all` and `boundary()` empties it at the start of every
  chunk; outside a scope nothing is cached and every check runs in full as before.
  Inside one: (1) `safe_path`, `store.safe` and the policy symlink checks always
  `lstat` the path and its parent, and stop walking up at an ancestor whose
  `lstat` (device, inode, mode) equals the one recorded when it was found clean;
  a path that does not exist yet (the target of a write that creates it) gets the
  full walk, and only existence probes of SQLite sidecars and journals use the
  cache; (2) `policy.for_root` returns a copy of the policy it loaded for that
  root while the (device, inode, size, mtime_ns, ctime_ns, mode) identity of every
  policy file, the policy directories' symlink checks and the in-process
  `SETTINGS` are unchanged, and `policy.fingerprint` / `extract.fingerprint` are
  remembered under those identities plus the source files' identity;
  (3) `validate_instance_roots` reuses a result confirmed in full earlier in the
  chunk after comparing the migration lock, policy files, instance binding and
  store files, and skips the storage-root directory components until the next
  boundary. Refusals are never cached, nothing is shared across roots, threads or
  processes, and `O_NOFOLLOW` opens, permission checks and store probes are
  unchanged. What a chunk can miss: a symlink swapped into an unchanged higher
  ancestor, or a storage-root component, after it was confirmed within the same
  chunk; it is refused at the next chunk boundary (at most `BATCH_SIZE` documents
  later), before any further chunk writes. Evidence: `tests/test_validation_scope.py`
  (symlinked or replaced ancestor, root swapped for a symlink between chunks, policy
  edited between chunks and mid-scope, migration lock, substituted store, loosened
  permissions, no sharing across roots, threads or processes, identical catalog and
  report with and without the scope). Measurements: Kata ajmk and its PR.
- **Topology.** One instance is one full clone: its own checkout, `.venv`,
  `config/*.local.json`, `.local/runbook/`, inbox and stores. Policy is resolved per `--root` on
  every operation; a root without its own policy files gets only the versioned
  defaults (`tests/test_policy_isolation.py`). Instances can run different
  versions. The reason is isolation by filesystem with no cross-instance code
  path; the cost is N environments to upgrade (reasoning, not measured).
  `.local/instance.json` records ids and layout only. It deliberately does not
  record the distribution version, store contract versions or interpreter minor:
  the stores refuse a mismatched contract themselves (section 1, `contract_hash`,
  `user_version`, application id), `git log` in the clone is the distribution
  version, and nothing would read a second copy (Kata 7jkt decision). Upstream
  acquisition, connector credentials and `collector.receipt/v1` retention live
  outside `the_librarian` in `the_collector`, which exports a deterministic
  read-only cohort directory (`collector export cohort-inbox --material-only`)
  consumed by the instance's `cohort.qualify` runbook without dirtying tracked
  Git files (`tests/test_intake_cohort.py::QualifyTests::test_collector_material_only_cohort_inbox_handoff_updates_incrementally_across_revisions`).
