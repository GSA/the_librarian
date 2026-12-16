## 5. Catalog validation, writers and cost

This section is the product of several performance passes. The current behavior
is what matters; the chain of how it got here is in git history and the Katas
(fg46, yxc2, 2c1h, wjf9, 2r8q, 3re5, 2vfn, 1mbc, 2rye).

### What a catalog write validates

1. **Receipt.** A validation receipt in `<catalog home>/.local/read-validation.json`
   records the state a full validation produced and a *binding*: for a plain
   rollback-journal database, the file identity (device, inode, size, mtime_ns,
   ctime_ns, SQLite change counter) plus the validator-file hash (`VALIDATOR_FILES`:
   `catalog_store.py`, `storage.py`, `backups.py` and `contracts.py`) and runtime
   versions; otherwise (journal or WAL present, or no `sqlite_dbpage`) the SHA-256
   of the exact database bytes. A receipt is trusted for as long as it covers exactly
   the file (Kata 91h5): there is no daily expiry. `validated_on` only records the UTC
   date of the last full replay for the audit report. The byte-hash path is tested on every
   build by hiding the table (`without_dbpage`) and natively by the `test-no-dbpage` CI leg.
   What replaces the daily check is the scheduled audit ("Store validation cadence" below).
2. **Trusted head.** When the binding matches, the writer takes the state from the
   receipt (it must equal the state re-derived from the database head); otherwise
   it runs a full `inspect`. An unreadable receipt only costs a replay; it never
   blocks a write.
3. **Delta.** `contracts.validate_delta` checks only the batch, referrers of
   rewritten records, moved path claims and parent chains, through indexed lookups,
   and refuses what `validate_graph` would refuse on the same history. Idempotency
   (`request_id`, `input_hash`), the rebase pin lookup and "did a later revision
   write this record" use indexed queries.
4. **Re-check** under `BEGIN IMMEDIATE` compares the binding, not a second replay.
5. **Attestation.** After a successful commit the writer writes the receipt for
   the new bytes (best effort). A crash after COMMIT leaves a receipt that no
   longer matches, so the next reader or writer validates in full and the retry is
   idempotent.
6. **First write of a UTC day** replays nothing when a receipt covers the file (Kata 91h5):
   the daily snapshot is the serialized image of the validated transaction, written, fsynced
   and re-hashed against that image, so the work under the writer lock is the snapshot copy
   itself. Without a receipt (a new catalog, a changed file or validator code) the writer
   replays once (`inspect` with `detail=False`, state only), as any writer does, and the
   snapshot is that replay's image. `inspect` decodes and encodes each payload once, falls
   back to the original step-by-step checks on any irregularity, and streams revisions and
   versions. `status --audit`, `verify_backup`, restore, `migrate-indexes` and
   `python -m tools.store_audit` always replay in full.

Measured when written, on synthetic catalogs of four records per registration
(shared host; compare shapes, rerun the benchmarks before relying on a figure):
lock hold for a normal write fell from 5.7 s to 0.33 s at 25,600 registrations
before identity binding, and to about 0.14 s after; a validated read fell from 84
to 0.8 ms; the first write of a day was about 2.8 s of lock hold at 25,600
registrations and 11 s at 100,000; a body-free read of one production-sized
catalog (63k records, 22.5k revisions, 92 MB) put one full `inspect` at about 4.4 s
before the last speedup. Reproduce with the tools in `tools/diagnostics/`
(`catalog_lock_benchmark.py`, `catalog_commit_ceiling.py`,
`catalog_daily_replay_benchmark.py`, `ingest_benchmark.py`,
`ledger_scale_benchmark.py`, `upload_planning_benchmark.py`,
`ledger_verify_benchmark.py`, `progress_benchmark.py`, `catalog_contention_budget.py`). Use synthetic
fixtures only. Each runs as a script and, through `tools/diagnostics/_harness.py`, imports `tools`
from the checkout given by `--tree` (default: its own), so two revisions can be compared on the same
fixtures.

Evidence: `tests/test_catalog_delta_commit.py` (randomized and named equivalence
with `validate_graph`, tamper classes, forged receipts, crash after commit,
rebase, daily snapshot on the fast path), `tests/test_catalog_identity_binding.py`,
`tests/test_catalog_daily_snapshot.py`, `tests/test_catalog_inspect_equivalence.py`
(production `inspect` vs a verbatim copy in `tests/reference_inspect.py` on a
valid history and about 100 tamperings: same result or same refusal message),
`tests/test_validation_cost.py`.

### Store validation cadence (Kata 91h5)

Reads and writes do not replay a store's history once per UTC day or once per process. The owner
is the only provider of documents and nobody edits the instance's files by hand (later automated
ingestion is the only other writer, and it is controlled), so a recorded hash is the reference
and an unexpected change is *detected and flagged*, not defended against in real time. This
supersedes the daily full check kept by Kata qwtp (D2).

- **Review-event receipt.** `<review events home>/.local/read-validation.json` (0700 directory,
  0600 file, canonical JSON with a checksum) holds the validated state and its binding: the
  file identity (device, inode, size, mtime_ns, ctime_ns, SQLite change counter), the contract
  hash, the SHA-256 of `event_history.py`, `review_events.py` and the item schema, and the
  Python, SQLite, `jsonschema` and `referencing` versions. It is rewritten after every full
  replay and every delta, best effort. A new process that finds a receipt for this code and
  contract trusts it exactly as the in-process memo is trusted: when the file's identity equals
  the receipt's, and the chain heads and correction count re-read from the file equal its state,
  it replays nothing; when only SQLite's own commits moved the identity (same file, larger, a
  new change counter) it verifies just the rows past the remembered head (`_extend`). The
  events themselves are not loaded: `StoredHistory` answers `event`, `superseded_by` and `at`
  from the store's unique keys on a read-only connection bounded by the snapshot's event count (an event
  appended later is never seen) and loads every row once, lazily, only for `events`,
  `successors` and `query`. A missing, oversized, malformed, group-readable, symlinked or
  wrongly checksummed receipt, one for other code, contract or runtime, or one whose store
  identity or contract differs, is a miss that costs one full replay and never a refusal. A
  full replay that refuses when asked for (an audit or publication, `full=True`) deletes the receipt,
  so no later process trusts that file; a refusing ordinary read leaves it, its identity already misses.
- **No daily expiry** in the catalog receipt, the review-event memo or the receipt above.
- **Where each tamper class is now detected**

  | Change to a store file | Detected |
  | --- | --- |
  | SQLite edit, raw edit or truncation that moves size, mtime, ctime or the change counter; a file swapped or restored; changed validator code, contract or runtime | at the next read or write (identity or binding differs), with the unchanged refusal |
  | Edit that restores size, mtime, ctime and change counter, or silent media corruption | by `status --audit` of the store, `python -m tools.store_audit`, backup verification or restore; not by reads or writes (before Kata 91h5: also by the first read or write of the next UTC day) |
  | Old review-event rows edited while the head, counts and change counter are made to look like a commit | the same audits (and publication, which reads with `full=True`) |
  | An actor who rewrites the file and its unkeyed receipt so they agree | the same audits; not a defense against that actor |

  Evidence: `tests/test_catalog_identity_binding.py` (`test_a_new_utc_day_replays_nothing`,
  `test_residual_identity_restoring_edit_is_served_until_an_audit_whatever_the_day`),
  `tests/test_catalog_delta_commit.py`
  (`test_first_write_of_each_day_no_longer_replays_so_a_forged_receipt_is_found_by_the_audit`),
  `tests/test_review_event_memo.py` (`test_residual_does_not_expire_with_the_utc_day_but_a_new_process_and_an_audit_find_it`),
  `tests/test_review_event_receipt.py` (a new process replays nothing and verifies only the delta,
  stored lookups equal replayed ones, every receipt defect is a miss, an audit re-baselines and a
  failing one removes the receipt), `tests/test_store_audit.py`.
- **First write of a day.** The writer's replay under the lock is gone when a receipt covers the
  file; what remains under the lock is the daily snapshot itself (serialize, write, fsync, hash,
  retention). The snapshot is the image of a validated transaction, so it is not replayed; whether
  its bytes are a valid store is checked by `verify-backup`, restore and the audit of the newest
  backup, as for every snapshot older than the one just written.
- **Scheduled audit.** `python -m tools.store_audit --root ROOT` replays the catalog
  (`status --audit`), the review events (`status --audit`, which also re-baselines the receipt),
  the claim corrections, agent learnings, agent contradictions and document validity when those stores exist (reported as `claim-corrections`,
  `agent-learnings`, `agent-contradictions` and `document-validity`; each replays on every read, so has no receipt) and the intake ledger (`intake audit`),
  verifies the newest backup of every store but the ledger against its receipt (`--no-backups` skips that), and prints one body-free JSON object:
  `ok`, and per store `ok`, the state it verified or the refusal, and the seconds taken. A failing
  store is reported and the others still run; exit status 0 when everything verified, 1 when any
  store was flagged, 2 for a usage error. It takes no writer lock and changes nothing except the
  baseline receipts described above. It does not check the files under the instance's data roots
  (extractions, originals, sidecars): that is the integrity audit of Kata xv0n (`tools.context_index.integrity`). Run it from cron or
  a systemd timer, for example `17 3 * * * cd /path/to/instance && .venv/bin/python -m
  tools.store_audit --root . >> .local/store-audit.log 2>&1`, outside an intake run when the host is
  small (it holds a read transaction while it replays, as `status --audit` does). The daily verified
  backup stays.
- **Measured** (one production-sized instance, read only through a throwaway overlay, nothing
  written to it; 51.5k review events, 132k-revision 865 MB catalog; wall time, peak RSS of the
  process):

  | | before | after |
  | --- | --- | --- |
  | review-event `read_snapshot` in a new process | 5.8 s, 665 MB | 0.01 s (0.05 s with start-up), 28 MB |
  | catalog `status` in a new process, first read of a UTC day | 18.4 s, 595 MB | 0.02 s, 27 MB |
  | catalog writer ready (replay) before the first write of a UTC day, under the writer lock | 21.8 s, 2.6 GB | 0.02 s, 27 MB |
  | whole first write of a day under the lock before the commit (writer ready plus daily snapshot) | 23.8 s, 4.2 GB | 2.0 s, 1.7 GB |
  | cold index `status`, freshness memo removed (with Kata xv0n's pin-based freshness, which reads `read_snapshot(root)`) | 10.8 s, 727 MB | 3.6 s, 223 MB |

  The first read after installing this code pays the old cost once, because receipts are bound to
  the validator code. The last row is the whole cold index read on main (xv0n) against this change
  on top of it: what remains is the review-event and catalog work of the freshness proof, not a
  replay of either store.
- **Not done here.** The ledger `progress` summary keeps its UTC-date key (it is a view, not a
  store gate). The index freshness memo has no daily expiry since Kata xv0n.
  Document-update ingestion does not exist; a re-pinned hash is the app writing a new catalog
  revision, which every receipt already follows as a delta.

### Lookup indexes and the `refs` table

A write needs two lookups into the committed state: the current records that reference a
record the batch rewrites (`referrers`), and the current artifacts that already hold a path
the batch moves (`claimants`). They used to be `instr(payload, ?)` scans over every current
record, so each write cost O(catalog) and a first ingest grew quadratically (at 40,000
synthetic documents the two scans were about half of the time per document).

- **Structures** (`LOOKUP_OBJECTS` in `tools/catalog/storage.py`, mirrored in `tools/schemas/catalog.sql`):
  partial expression indexes on `versions` for `$.data.path`, `receipt_id`, `parent_id`,
  `artifact_id`, `from_id` and `to_id`, and `refs(ref, revision, ordinal)`, one row per
  `source_ids` entry of every *receipt version*, kept by an `AFTER INSERT` trigger on `versions`.
  `source_ids` is an array, which an expression index cannot cover. `refs` is keyed by version,
  not record, so it is append-only like `versions` (a rewritten receipt adds rows and deletes none)
  and the lookup keeps only versions that are still current. The probe is one `IN (...)` query per
  field joined to `current_records` by `EXISTS`, not `JOIN`: a join made SQLite scan.
  Nothing in them is authority; they are derived from `versions`.
- **Two valid shapes.** `inspect` accepts a catalog with none of the structures (`legacy`, the
  scans, slower and decision-identical) or with all of them exactly as specified (`indexed`; the
  `sqlite_master` SQL of every object is compared with the code's text, and `refs` must equal the
  rows the replayed payloads imply). Anything between, a changed definition or a missing,
  extra, altered or moved `refs` row is refused ("Catalog lookup structures are incomplete or
  differ ..."). `PRAGMA integrity_check` already covers the index pages. A forged receipt cannot hide this
  past `audit`, like any other edit.
- **Schema version unchanged.** The authority data, the hash chain, every state token and the
  `contract_version` metadata are the same, so `VERSION` stays 1. Bumping it would refuse every existing
  catalog and invalidate every backup receipt (`backup_version == VERSION`) for a change that
  adds no authority data. The cost of this choice is that two binaries disagree about shape only in speed:
  a catalog written by older code keeps working (the trigger keeps `refs` current for any writer, including
  an older binary), and older `inspect` ignores the extra objects.
- **Migration.** New catalogs get the structures at `init`. An existing catalog is migrated explicitly
  and never implicitly: `python -m tools.initialize --migrate-catalog-indexes` (or
  `python -m tools.catalog.catalog_store migrate-indexes [--check|--rebuild]`). Under the writer lock and one
  `BEGIN IMMEDIATE` transaction it fully inspects, publishes a verified `pre-index-migration` snapshot,
  creates the indexes, fills `refs`, inspects again and requires the identical state, then commits and
  attests the new bytes. Any failure rolls back. A killed process leaves SQLite's rollback journal, which
  `connect` refuses like any other unsupported sidecar; `migrate-indexes --recover` (writer lock held; WAL and
  shared-memory sidecars still refused) lets SQLite roll it back to the earlier, `legacy` file, fully verifies it and
  migrates. A second run only verifies. `--rebuild` drops damaged or half-present structures in the same transaction and recreates them,
  and succeeds only if the rest of the catalog verifies. `--check` writes nothing.
- **Restore.** A snapshot taken after the migration carries the structures and restores as `indexed`; a
  snapshot from before it restores as `legacy` and works unchanged (slower) until `migrate-indexes` is run
  again. `audit` and `verify-backup` verify whichever shape they find.
- **Receipt-scoped reads.** On an `indexed` catalog, `read_records(receipt=...)` (the standing
  registration check reads one per review and select stage) computes the receipt's scope with the same
  `EXISTS` probes on the lookup indexes and filters by that id set; a `legacy` or partial catalog keeps
  the scan form. Both forms return the same records and totals. Measured on a 236,084-record production
  catalog: about 450 ms per scoped read in the scan form, under 1 ms with the probes. Evidence:
  `tests/test_catalog_lookup_indexes.py::test_a_receipt_scoped_read_probes_the_indexes` and the
  receipt-scoped comparison in `test_random_histories_decide_alike_with_and_without_the_indexes`.
- Measured on synthetic production-shaped catalogs (4 and 3 records per document; shared host, CPU time
  per document of a first ingest into a catalog already holding N documents): 130 to 103 ms at 2,000,
  296 to 126 ms at 10,000, 977 to 260 ms at 40,000; the catalog grows 10% at 40,000 (291 to 311 MB) and the migration
  takes about 20 s there. Rerun with `tools/diagnostics/ingest_benchmark.py` on a seeded instance.
- Evidence: `tests/test_catalog_lookup_indexes.py` (randomized decisions equal with and without the
  indexes and equal to `validate_graph`; referrer and claimant results equal brute force on every step; a
  receipt whose `source_ids` reference an existing source; only current receipt versions count;
  query plans use indexes, no scan; tamper tests for each dropped or altered index, `refs` table, trigger
  and row; a corrupted index page; migration idempotency, snapshot, failed and killed migration,
  rebuild, restore of an older snapshot, command line), and `tests/test_catalog_inspect_equivalence.py`
  (`inspect` equals the reference on both shapes).

### Trust model and residual risk (kept)

- The catalog receipt is **unkeyed**. For the **catalog**, an actor who rewrites the
  database *and* the receipt so that they
  agree, or who rewrites the file while restoring size, mtime, ctime and the change
  counter, can get a write or read accepted without a replay; `status --audit`, the scheduled
  audit and backup verification replay all history and refuse (no longer the next UTC day's
  read or write: Kata 91h5). For the **intake ledger** nothing is trusted on the strength of a stored
  marker any more (Kata qwtp): a writer checks structure only, so an edit that keeps SQLite
  sound (a changed digest or status) is served to writers until `intake.cli audit` or a
  `progress` read verifies it, with no daily bound. Catalog audit and
  backup verification do not validate the ledger. Neither is a defense against that
  actor. Pinned by `tests/test_intake_ledger_scaling.py::CadenceTests`
  (`test_the_documented_residual_a_digest_edit_is_served_to_writers_until_audit`).
- What the byte-hash binding saw and the identity binding does not: silent media
  corruption with no write through the OS, and an identity-restoring edit. Both
  are caught by the next audit (`status --audit`, `tools.store_audit`); there is no daily full
  check any more (Kata 91h5), so the window is the audit interval the owner schedules. Everything else refuses at the next read or write: SQLite edits, raw
  same-size `pwrite`s (even with mtime restored, because `utime` moves ctime), a
  replaced file, a restored older file.
- Evidence: `tests/test_catalog_identity_binding.py` (`test_raw_same_size_edit_is_refused`,
  `test_raw_edit_with_restored_mtime_is_refused_because_utime_moves_ctime`,
  `test_residual_identity_restoring_edit_is_served_until_an_audit_whatever_the_day`,
  `test_audit_always_replays`), `tests/test_catalog_delta_commit.py`
  (`test_forged_receipt_for_other_bytes_does_not_vouch_for_tampered_bytes`,
  `test_first_write_of_each_day_no_longer_replays_so_a_forged_receipt_is_found_by_the_audit`,
  `test_documented_residual_forged_receipt_is_trusted_until_an_audit`).
  The ledger has no receipt to forge: writers check structure only (see "Intake ledger"), and that
  residual is pinned by `CadenceTests` as above (Kata yy1k, qwtp).
- **Never close a descriptor on a database file while a connection to it is open
  in this process.** On POSIX, closing any descriptor drops all of the process's
  fcntl locks on that file, including SQLite's, which let a concurrent commit tear a
  validating reader's snapshot (observed as spurious "Current records differ" and
  "database disk image is malformed"). `tools/file_identity.py` therefore reads
  stat fields from the path and the change counter from page 1 through the open
  connection. The catalog and review-event `connect` share its `KeyedConnection`,
  which remembers the (device, inode) opened so a memo is never bound to a file
  moved into the path later. Evidence: `tests/test_file_identity_locks.py`.

### Review-event validation

Every read of the review-event history (`event_reader.read_snapshot`, `event_store.status`,
`append`) used to validate all of it: SQLite integrity, hash chains, schema, correction
index. `qualify` did that about nine times per entry, so its serial toolkit cost grew about
1.1 ms per prior event (Kata r71k, from efz3).

- **Memo.** `event_history.inspect(..., reuse=True)` (`tools/review_events/event_history.py`,
  which also holds the store's SQL and validation) keeps the last validated result per
  database file **in process memory** (never written to disk, at most eight files). It is
  reused only when the file's identity (device, inode, size, mtime_ns, ctime_ns, SQLite
  change counter, from `tools/file_identity.py`), the installed contract hash and the UTC
  date all equal those of the validation, the connection was opened by
  `event_store.connect` on that same device and inode, and the chain heads and correction
  count re-read from the file equal the remembered state. A journal or WAL beside the
  file, a build without `sqlite_dbpage`, or any other connection validates in full and
  stores nothing. A result is stored only when the identity is the same before and after
  the pass, so a commit that lands during validation is never remembered; a failed
  validation is never stored. Callers receive fresh state and event-list containers (the
  event dictionaries are shared and read-only by contract).
  Without `sqlite_dbpage` (Ubuntu 24.04's SQLite) every read therefore replays in full and the
  identity-bound residuals above do not exist; `WithoutDbpage` in `tests/test_review_event_memo.py` and
  the `test-no-dbpage` CI leg (Kata 8rzp) hold that, and tests of the identity path skip there.
- **Read locks and busy waits (Kata xeb8).** Review-event connections used SQLite's busy
  timeout 0, and a full replay (a cold `progress` render, or a publication's `read_snapshot(full=True)`) held its read transaction, and so its
  SHARED lock, for the whole O(history) validation (6.5 s at 13,000 events). A running
  `progress-serve` therefore made concurrent review-event appends fail at once with
  `sqlite3.OperationalError`, which intake records as retryable `sqlite-operational`.
  Now `event_store.BUSY_TIMEOUT_SECONDS` (10 s, as the catalog's) is the busy wait of
  every review-event connection, and `event_reader.read_snapshot` passes `release=True` to `event_history.view`,
  so a full pass reads every row inside one transaction and commits it before any
  validation; its longest hold at 13,000 events fell from 6.5 s to 0.04 s. The result is
  still one snapshot, memoized only if the file identity is unchanged afterwards (the
  rule above). Journal mode, `synchronous` and the identity proofs are unchanged. Tests:
  `tests/test_progress_contention.py` (a writer with a 0.4 s wait commits throughout a
  1.5 s replay, in `read_snapshot(full=True)` and in the cold `progress` read; a writer
  waits out a reader's brief hold). Measured holds for the other stores, which did not
  cause the failures, are under "Intake ledger" and `progress` below.
- **Catalog read locks and the identity probe (Kata 8as8).** Two multi-hour `cohort qualify`
  runs died with "Invalid store identity at .../catalog.sqlite3: database is locked". In
  rollback-journal mode a catalog writer's commit (the run's own `standing-select`) holds
  PENDING while readers finish, and every new reader, the 5 s instance-identity probe
  (`policy._probe_store_id`) among them, fails meanwhile. The long readers were the index
  freshness check (`renditions.inputs` → `read_records_by_receipt`, about 6 s at 458,000
  current records, on every `progress-serve` render and twice per MCP call; since Kata t5df
  only on a miss of the [freshness memo](#index-freshness-from-ingest-pins-and-the-integrity-audit-kata-xv0n-earlier-t5df-17b0)) and the
  `progress` catalog panel's full inspection (about 21 s) when no receipt vouched.
  `read_records_by_receipt` now copies the validated snapshot's current records into a
  temporary table and commits before its joins and lookups, which read only that copy. The
  `progress` panel never inspects or hashes a catalog larger than `progress.INSPECT_LIMIT`
  (32 MiB; `_binding(hash_bytes=False)` gives no byte binding): without an identity-bound
  receipt (or this process's memo) it reports `unvalidated`, and its render
  runs the index check, which leaves a receipt, first. The cohort side waits a busy store out: `tools/intake/store_busy.py`
  retries a call that failed only on a SQLite busy/locked error (in its cause chain) with
  backoff for up to 300 s, then raises the retryable `store_busy`, never an identity error.
  The model-review findings probe and each entry's review-and-select settle use it; a settle
  retry restores the entry and token usage first and passes a review that already succeeded
  (prefetched or made by the failed attempt) as its prefetched review, so it is charged once and
  never paid for again. WAL was not adopted: the stores require `journal_mode=delete`, refuse `-wal`
  sidecars, and bind receipts to the header change counter and file bytes that WAL does not
  maintain. Tests: `tests/test_store_busy.py` (a writer can take EXCLUSIVE while batch reads
  page their results; bounded retry; settle retry), `tests/test_progress_scale.py`
  (`CatalogTests`: a large catalog is never inspected or hashed).
- **Invalidation.** Any commit (by this or another process) is verified as a delta; a restore,
  swapped file, same-size edit (even with a restored mtime, because `utime` moves ctime) or
  changed contract, validator code or runtime misses and revalidates everything with the
  unchanged refusals. A new UTC day no longer does (Kata 91h5). `event_store.py audit` (and `status(audit=True)`) always replays
  and first forgets the file, so a refusing audit leaves nothing to serve.
- **Cost.** Synthetic, zero-latency stub, concurrency 1, `nice`d on a shared host
  (`qualify` per-entry serial ms, first decile to last decile): 400 documents 89 to 432
  before, 66 to 149 after (mean 257 to 104); 1,200 documents 168 to 1,425 before, 120 to 388
  after (mean 770 to 242; qualify total 937 s to 303 s). Results, event ids and the manifest are unchanged (the `qualify` tests
  are the same). The memo left each commit costing one full validation at the next read, each
  append validating `existing + incoming`, and several snapshot reads per entry (Kata m0tg
  removes those; below).
- **Delta verification** (Kata m0tg). When the file's identity moved only the way SQLite's own
  commit moves it (same device and inode, not smaller, a new change counter) and the remembered
  chain heads are still in the file, `event_history.view` verifies only the rows past them:
  their hash chain from the remembered head, batch chain and membership, payload hashes,
  the contract and the correction links (`validate_delta`, which checks the new events against
  the memoized `History` index through the `known`/`taken` hooks of `review_events.validate`),
  and that the correction table grew by exactly the new links. `append` likewise checks only
  its incoming events (duplicate ID, imported origin, correction targets, conflicting branches)
  against that index. Any failure of the delta falls back to the full pass, which refuses with
  its exact message. **Rows before the remembered head are not read again until the next full
  check**: `audit`, a backup, publication (`read_snapshot(root, full=True)`, used by
  `standing_publication.authorize_publication` and by index build, so publication still re-validates
  everything it serves), a different contract, a swapped file,
  or any identity change SQLite did not make (an out-of-band write leaves the counter alone and
  is refused at once, as before). The residual below widens by one case: an edit to an old
  row that also bumps the change counter and leaves the heads alone is served until that next
  full check. `History` indexes events by ID and by source locator, so `Snapshot.event` and
  `Snapshot.at` are constant time, and `qualify`'s standing adapters share one snapshot per
  stage (`adapters.OneRead`) instead of reading four to five times. A snapshot builds its `events` list and `successors` map only on first use, so state, indexed lookups and `append` do no work proportional to the history. Measured with `tools/diagnostics/review_event_scale_benchmark.py` (synthetic, `nice`d): per-entry read, lookup and one-event append stay flat at about 1 ms, 5 microseconds and 15 ms from 1,000 to 13,000 events; replaying the whole history (`--no-delta`, the earlier behaviour) costs 72 ms and 215 ms at 1,000 events and 317 ms and 697 ms at 4,000. Evidence:
  `tests/test_review_event_memo.py::DeltaVerification` and the memo tamper cases (every
  existing refusal still refuses), `tests/test_standing.py`.
- **Residual** (the catalog receipt's, 0017). The memo is unkeyed. An edit that restores
  size, mtime, ctime and the change counter *and* leaves the last event and batch hashes
  and the correction count unchanged is served, by this process's memo and by the persisted
  receipt in any new process, until an audit (`status --audit`, `tools.store_audit`), which
  replays everything and refuses; a refusing audit also deletes the receipt, so no later reader
  trusts the file. It is not a defense against an actor who can write the file.
  Evidence: `tests/test_review_event_memo.py` (reuse, same-size edit with and without
  restored mtime, swapped and swapped-tampered file, a connection opened before a swap,
  a concurrent writer process's commit, an overlapping commit, the stated residual and its
  expiry, contract change, audit).

### Index freshness from ingest pins, and the integrity audit (Kata xv0n; earlier t5df, 17b0)

Every index read (`status`, `search`, `get`, `get-many`, claim corrections and the `progress` index
panel) checks freshness before and after it reads. The check compares the index's stored
`rendition_identity` with the current one. Hashes recorded at ingest are the reference: the owner is
the only provider of documents, nobody edits files under the instance's data and source roots by
hand, and the only other writer will be controlled automated ingestion. So the system detects and
flags an unexpected change; it does not defend against one in real time, on every read.

- **Identity from pins.** `renditions.pinned_identity` computes the identity from the stores alone:
  for each selection, the stored text of its receipt, original, rendition and `rendition-of` records
  and of the original's `preserved-metadata` submission sidecar (each record carries the SHA-256,
  size and path taken at ingest), the selection's own fields, and, when any selection is
  `docling` or lists `review_event_ids`, the review-event `state_token`. It opens no selected file.
  `tools/catalog/pins.py` reads those records with keyed lookups in one validated snapshot, with no
  copy of the current-record table. The checks that need only the catalog's records still refuse
  (rendition registered under the original, same path and hash, `indexed` coverage, policy allows the
  original, one sidecar). Freshness reads the review events with `read_snapshot(root)`, not
  `full=True`: the review-event store's own validation decides what that costs.
- **Build verifies in full.** `renditions.inputs` (publication: build, the `adapters` guards and
  build's post-check) still opens and re-validates every selected extraction, original and submission
  sidecar and the review qualification, and hashes the same pin texts into the same identity
  (`tests/test_workspace.py::test_identity_read_from_the_pins_equals_the_fully_verified_one`). An index
  built from files that verified at publication is fresh while the catalog's pins and the review state
  are unchanged. A catalog commit that re-pins a file (the form a future document-update ingestion will
  take) changes the identity and so makes the index stale, as it should.
- **Changed guarantee.** A selected extraction, original or sidecar modified, replaced or removed after
  ingest is **no longer a freshness failure**; readers no longer reopen those files. It is detected by
  the audit (below), by a verified read of that file, and by the next build (which refuses it).
  The old tamper tests that expected a reader to refuse are replaced, not removed:
  `tests/test_workspace.py::test_a_changed_retained_file_is_no_freshness_failure_but_the_audit_and_verified_reads_report_it`
  (same-size original, extraction bytes, a removed extraction and a symlink-swapped one: freshness
  passes; the audit reports path, kind and problem; `read_verified` refuses; build refuses),
  `::test_identity_read_from_the_pins_equals_the_fully_verified_one` and
  `::test_freshness_identity_opens_no_selected_file_and_the_memo_signs_the_stores` (an audit hook shows
  no selected file is opened). Unchanged: path-traversal, symlink and permission checks on every file a
  reader or the build opens, the catalog and review-event hash chains, treating document text as
  untrusted, and backups.
- **Integrity audit** (`python -m tools.context_index.integrity audit --root ROOT`; `tools/context_index/integrity.py`).
  It reads the catalog's present artifacts that carry a path and a hash (originals, retained
  extractions, submission sidecars, anything else registered), re-hashes each in up to four forked
  workers (the pool shared with the identity check, `tools/context_index/forked.py`, from a
  single-threaded process only; any doubt falls back to the sequential loop with the same result) and
  reports each mismatch with its path, kind (`original`, `extraction`, `sidecar`, or the artifact
  role), problem (`hash-differs`, `size-differs`, `missing`, `symlink`, `not-a-file`, `unreadable`,
  `unsafe-path`), expected and found hash and record. It lists at most `--limit` (default 1,000) but
  counts all. It is read-only (the catalog's read transaction ends before any file is hashed; the catalog is
  read through `observed_state`, so a missing or expired read-validation receipt is not rewritten; the
  audit writes nothing under the instance), never fails a read, and exits 0 clean, 1 with mismatches, 2 when it
  could not run (for a scheduler to alert on). `check PATH...` verifies named files the same way.
  README.md ("Integrity audit") shows a cron and a systemd timer. Evidence: `tests/test_integrity.py`.
- **Flagging a changed file per document** (Kata ejm8; `tools/context_index/flags.py`). A changed file
  does not fail the index; the document it belongs to is served **marked**, not withheld. Decision: the
  served text, locators and labels come from the index database, which was built from files verified
  at ingest, so a changed extraction, original or sidecar does not make that text wrong; what it
  undermines is the citation target (`source_location` into the original or extraction) and an
  `agent-generated` origin read from a sidecar. The document therefore gets the low-confidence reason
  `integrity-changed` (`confidence.REASONS`; details name the kind, path, problem and when the audit found
  it), its correction is "restore from backup or re-ingest through intake, rebuild, re-audit", and every
  other document is untouched. Withholding was rejected: it would hide verified ingest-time text and make
  one bad file an availability failure, against the owner's detect-and-flag direction.
  - **Where the flag comes from.** Reads still hash nothing. `integrity audit --record` (optionally
    `--db`) writes the audit result to a private (0600), checksummed report beside the index,
    `<index>.sqlite3.integrity.json` (ignored like the database), recording the index database's file
    identity, the audit start time, files checked, the mismatch count and every flagged document with its
    first three changed files (kind, path, problem, expected, found) and its changed-file count. Documents
    are resolved at record time from the index, so no cap on mismatches can leave a document unflagged. It is the only thing `--record` writes, never inside the data
    roots; plain `audit` still writes nothing. A reader loads it once per call (one small file) and
    ignores it unless it is private, owned by the user, within 64 MiB, checksum-valid and recorded for the
    very database being read; a rebuild replaces the database, so its flags end with it, and an audit
    that started before the index was replaced records nothing. A missing, corrupt, forged or foreign
    report means no flags: this is detection, not access control, and a forger who can write the index's
    `.local` directory has the same trust as the index database itself. A later clean audit clears a flag.
  - **Which documents.** A mismatch flags the indexed document at the same path (an extraction), and every
    selected rendition whose `source.path` is a changed original or whose receipt's sidecar changed (one
    `rendition_documents` pass over the index, no file read).
  - **Where it shows.** `search` hits and `get`/`get-many` pieces and documents carry the reason and the
    top-level legend explains it; `--low-confidence last|exclude` treat flagged documents like other low
    ones (counted in `low_confidence_excluded`). `status` adds `integrity: {audit, audited_at, checked,
    mismatches, flagged_documents, documents (at most 20, with the changed files), documents_not_listed,
    resolve}`; with no matching report it says `audit: none-for-this-index` and how to record one rather
    than implying a clean index. The progress text and page show the same count, list and command, and the
    paths and hashes in them are untrusted text (escaped, truncated to 200 characters). The stored label is
    unchanged, so an index is not stale for the reason and needs no rebuild beyond the one this code
    change causes (engine fingerprint).
  - **Publication.** Build and the publication guards still verify every selected file in full. When that
    fails, `build` now names every selected file that differs from its pin (kind, path, problem, expected,
    found; the first 20 and a count), refuses to publish, and leaves the prior index in place, still
    readable and flagged. Partial publication that excludes mismatched selections was not built: it would
    change the manifest/index relationship and the intake publication evidence; re-ingest and select the
    repaired document instead. A failure that is not a changed file keeps its own message.
  - **Changed guarantee.** Until now a changed retained file, once detected, took no part in reads; xv0n
    made it a non-failure and left detection to a report nobody read at read time. Now a read surfaces the
    last recorded audit's finding on the affected document only. The guarantee that a mismatched file is
    never *published* is unchanged (build refuses). Freshness still does not read files, so a change
    made after the last recorded audit is not flagged until the next one (the audit schedule bounds it;
    `read_verified` still refuses one file at a time).
  - Evidence (`tests/test_integrity_flags.py`):
    `::test_a_changed_file_flags_its_document_and_every_other_document_still_serves`,
    `::test_a_changed_original_flags_the_documents_extracted_from_it`,
    `::test_a_changed_original_flags_only_its_own_renditions`,
    `::test_every_flagged_document_is_recorded_however_many_files_changed`,
    `::test_low_confidence_exclude_and_last_treat_a_flagged_document_like_any_low_one`,
    `::test_a_clean_re_audit_clears_the_flag`, `::test_a_rebuilt_index_does_not_inherit_the_old_report`,
    `::test_a_forged_foreign_or_unsafe_report_means_no_flags`,
    `::test_the_audit_does_not_record_for_an_index_replaced_while_it_ran`,
    `::test_without_a_recorded_audit_status_says_so_instead_of_implying_clean`,
    `::test_flagged_documents_are_listed_up_to_a_cap_with_the_rest_counted`,
    `::test_get_many_labels_each_document_and_the_legend_explains_the_reason`,
    `::test_the_progress_panel_counts_and_lists_the_flagged_documents_with_the_resolution`,
    and `PublicationTests::test_a_build_refuses_every_changed_selected_file_at_once_and_keeps_the_prior_index` and
    `::test_a_missing_extraction_and_a_changed_original_are_both_named`.
- **Verified reads.** `integrity.read_verified(root, path)` opens one retained file, checks its SHA-256
  against the catalog's current pin (one hash per file actually opened) and returns the bytes or raises
  `IntegrityMismatch` with the same report entry. Any retrieval that opens an original or retained
  extraction beyond the index (for example a deeper search) must read through it. The retrieval paths
  today (`search`, `get`, `get-many`) answer from the index and open no original, so none calls it
  yet. Evidence: `tests/test_integrity.py::test_a_verified_read_returns_the_pinned_bytes_and_refuses_unpinned_paths`
  and `::test_a_changed_file_does_not_stop_reads_but_a_verified_read_refuses_it`.
- **Document updates.** Not built. The reference is the catalog's *current* record for a path, so an
  ingestion that re-pins a path through the catalog changes what freshness, the audit and verified reads
  expect without a code change (`tests/test_integrity.py::test_the_audit_follows_the_catalog_when_a_path_is_re_pinned`).
- **Memo** (`tools/context_index/proof_cache.py`, simplified; its private checksummed file is read and
  written by `tools/signed_json.py`, shared with `flags.py`). It remembers only the identity, in the
  ignored file `<index>.sqlite3.freshness.json`, so the pin reads are skipped while the catalog (and the
  review-event store, when selections need it) keep their exact file identity. The key is a SHA-256 of
  the memo format, instance root, `renditions` configuration, `policy.fingerprint`, validated roots, the
  hash of every toolkit `.py`, `.json` and `.sql` file and the runtime (Python, SQLite, Unicode data,
  `jsonschema`, `referencing`). It signs an `lstat` identity (device, inode, mode, size, mtime_ns,
  ctime_ns) of the stores only, no selected file or directory, and **has no UTC-date key**. A hit also
  needs a private (0600), non-symlink, owned memo of at most 1 MiB with a valid checksum, and no
  `-journal`, `-wal` or `-shm` beside a signed store. It is written only when the stores did not change
  during the computation and are older than 2 s (git's "racily clean" rule), through an
  `O_EXCL|O_NOFOLLOW` temporary file. Any other state is a miss. Publication never reuses it; `build`
  leaves its identity behind. Evidence (`tests/test_workspace.py`):
  `::test_build_leaves_a_private_freshness_proof_that_readers_reuse_without_the_full_proof`,
  `::test_freshness_proof_memo_misses_on_store_and_configuration_changes`,
  `::test_freshness_proof_memo_binds_the_review_event_store_when_selections_are_reviewed`,
  `::test_corrupt_forged_or_unsafe_freshness_proof_memo_is_ignored`,
  `::test_freshness_proof_with_racily_new_inputs_is_not_remembered`.
- **Cost** (read-only on an instance with 50,000 selected renditions, 40,000 review events and an
  865 MB catalog; immutable SQLite URIs, nothing written to the instance, intake running; the tables of
  the sibling Kata on store validation apply on top): cold `status` (the catalog and review-event stores
  already attested by their receipts) took 25.9 s wall and 1.85 GB peak RSS (the two checks of one
  `status`: 24.2 s cold, 1.2 s warm), and with this change 9.4 s wall and 0.71 GB (8.5 s cold:
  5.7 s the review-event replay and 2.4 s the pin reads and digest), a warm memo hit 0.35 s and 0.19 GB.
  Selection identity alone: 2.4-2.6 s here against 15.4 s for the full verification, with the same
  digest. The review-event replay is the sibling Kata's (store validation); the audit's cost is the
  retained files' bytes (about 1.7 GB read; the first run is cold-cache bound).
- **Residual.** The memo is unkeyed: an actor who can write the index's `.local` directory can forge it,
  the same trust as the index database itself. A file changed out of band is reported by the next audit,
  not by the read that opens it unless that read uses `read_verified`; an out-of-band edit of the catalog
  or review-event store is caught by those stores' own validation, unchanged here.

### Concurrent writers

- The catalog raises typed errors: `StaleState` (pin outdated), `WriterBusy`
  (writer lock still held after a bounded 10 s wait across processes; same-thread
  re-entry fails at once) and `ConflictingWrite`. Readers wait up to 10 s for an
  in-progress writer's journal and refuse an abandoned one.
  `submit(..., rebase=True)` accepts an outdated pin from this catalog's history
  when no later revision wrote any record in the request, and still validates the
  full graph; intake registration stages use it. There is one linear revision chain
  and no single-writer queue.
- Intake maps `StaleState`/`WriterBusy` to retryable `catalog-stale-state` /
  `catalog-busy`, `ConflictingWrite` to blocked `catalog-conflict`. A lost race
  wrote nothing, so it does not spend a stage's `max_attempts`. It is counted
  against a separate bound (`CONTENTION_BUDGET` = 30 per stage cycle, then
  dead-letter) and one `settle` call retries at most `CONTENTION_RETRIES` = 6 in a
  row (about 60 s at the 10 s wait) before leaving the stage `retryable`. Input
  faults and transient errors are still charged. `recover-conflicts [--apply]`
  replays legacy blocked registrations.
- Evidence: `tests/test_intake_concurrency.py` (rebase, busy, reader behavior,
  two processes commit every receipt once, the whole contention-budget group,
  `recover-conflicts`).
- Throughput is still serialized by the catalog writer lock. The commit ceiling at
  a 1,600-registration catalog was about 10 registrations/s with one writer when
  measured. Cohort `ingest` therefore batches (next section): the lock is taken, the head
  validated and the daily snapshot checked once per chunk of documents.

### Batched registration (`catalog.submit_batch`)

`catalog_store.submit_batch(root, members, actor=, reason=, rebase=True)` commits many documents'
records as ONE ordinary revision (one `revisions` row, `record_count` the sum of the members' records,
the usual hash chain and input hash; `submit` and `submit_batch` share `_writer` and `_commit_revision`).
Cohort `ingest` (`--batch-size`, default 50; 1 keeps `submit`, two revisions per document) uses it for
the receipt stage and again for the extraction-registration stage (`extract.register_batch`).

- **Member idempotency is a marker record.** Each member names a `marker`: a record it creates whose ID no
  other member or request creates (`A-upload-<submission>-original` for a receipt, `A-extract-<run>` for a
  registration). A member whose marker already has a first version equal to the member's own marker record is
  `present`: reported with the revision that wrote it and that revision's state, never written again. The same
  marker with other content is refused (`ConflictingWrite`). Batch revisions get the request ID
  `batch-<hash of the written markers>`, so a retry that writes a different subset never reuses one. `submit(...,
  marker=)` gives the one-at-a-time path the same property, so a document the batched path committed is
  idempotent under a stale pin there too. Only stages whose records contain exactly one receipt naming an
  original artifact (`adapters.receipt_marker`) batch; any other `catalog-submit` keeps its request ID.
- **Each member is judged as if committed alone, in order.** Its records must validate; no earlier accepted member
  may write one of its record IDs; its pin must be the head or (with `rebase`) a state in this history after which
  no revision wrote one of its records (`ConflictingWrite` or `StaleState` otherwise, for that member only).
  Accepted members go through one `validate_delta` over the union; only if the union is refused is each member
  validated in order over a layer of the earlier accepted members, which finds the refused ones (bisection by one
  pass, not by repeated commits). The write is one transaction: all accepted members or none; a guard or SQLite
  failure rolls the whole batch back, and a failure after COMMIT reports the committed revision for a retry.
- **Ledger.** `runner.run_batch` / `settle_batch` give every stage its own attempt, intent, evidence and status
  (`failure_status` is the one rule shared with `run`); a chunk's intents and attempts are one ledger commit
  before the native work and evidence is one commit after, a refused stage is recorded on that stage only, and a
  lost catalog race stays within the contention budget. Evidence names the committed revision, which the
  chunk's documents share, so a chunk's stages settle together. A chunk's ledger commits do not grow with its
  size (Kata gfpd): `upload.stage_submissions` stages the receipt requests of all its new submissions with one
  `store.stage_many` commit (one catalog read, IDs numbered across the chunk in order, so the records equal
  one-at-a-time staging; each retained copy is durable before the request that names it), the prepare requests
  of text-family documents are staged with one commit and settle through `run_batch` (`extract-prepare` is a
  batch operation that runs each stage alone), and the registration requests are staged with one commit.
  `stage_many` reports a refused request on that request alone, and inserts the accepted ones in one
  transaction. PDFs, images and converted office documents prepare in the chunk too (Kata 527a: the ledger
  lock is no longer held while a stage prepares, so a slow conversion no longer lengthens a hold others wait
  on; `cohort_runtime.convert_ahead` still converts them ahead of the ledger, up to `--concurrency` at once). `run` (the one-at-a-time path)
  also saves a new intent and records the running attempt in one commit; the intent is written first in the
  transaction, so it is durable whenever the attempt is, and a retry is never charged for an unfinished attempt.
- **Crash model.** A kill before the catalog COMMIT leaves SQLite's rollback journal and the prior revision
  (recovered like any killed catalog writer); a kill after it leaves the batch committed with stages still
  `running`, and the re-run finds each marker present and records its evidence; a kill between ledger members leaves
  an unfinished attempt that is reused. Retained copies, `registration.json` and `completion.json` are written
  without replacement and checked by content, so they too are completed, never duplicated.
- **Directory syncs per chunk (Kata 5n0q).** Each of those files is still written to a private partial file,
  fsynced and linked into place without replacement, but the directory entry is no longer synced after every
  link. `durable.batched_directory_syncs` defers the syncs of a stage to one `flush` that fsyncs each touched
  directory once (deepest first), and a stage flushes before anything that names the files: the chunk's retained
  copies before `store.stage_many` stages their requests, the chunk's renditions before `run_batch` records the
  prepare evidence, every `registration.json` before `catalog.submit_batch` commits the registrations, and the
  `completion.json` files after the commit before the ledger records the register evidence. A file found
  already present (an earlier run died after linking it) queues its directory again, so a rerun makes durable
  what the killed run may not have, and a directory created by a killed run has its parent synced too. Nothing
  else changes: the same files, names and bytes, no check weakened, and a failure inside a stage flushes nothing
  because nothing has committed yet. Outside a batch scope (`run` for one document, PDF, image and converted
  renditions, `upload.submit`) every sync happens at once as before. A text-family document goes from about
  15 fsyncs to about 8 in a 50-document chunk (10 to 5 directory syncs); the three files per document are kept.
  Evidence: `tests/test_intake_batch.py` (`DirectorySyncOrder`: no ledger or catalog commit and no recorded
  evidence while a directory entry made by a link, unlink or mkdir is unsynced, shown to fail when the flush is
  dropped; syncs per chunk; a kill before and after each flush completed by a re-run) and `tests/test_durable.py`.
- **Snapshots and receipts.** A chunk is one commit: one first-write-of-the-UTC-day replay and snapshot, one
  validation receipt, one lock hold. The lock is held for the chunk's validation and write (about the cost of one
  `submit` plus per-record encoding), not for the model-free extraction.
- **Compatibility.** The schema, `VERSION`, state tokens and revision hash chain are unchanged; `inspect` replays
  batch and single revisions identically, and history written before batching stays valid.

Evidence: `tests/test_catalog_batch.py` (one revision, idempotent markers, per-member rebase, refusal isolation
and equivalence with committing one by one on random inputs, kills before COMMIT/after COMMIT/after the receipt,
a failure between members, two-process contention) and `tests/test_intake_batch.py` (batched equals one-at-a-time
end state, revisions per chunk, ledger commits per chunk that do not grow with its size, `store.stage_many`,
failed documents isolated, a kill at 20 points of the chunk completed by a re-run
with no duplicate or lost document, two processes ingesting one instance). Measure with
`tools/diagnostics/batch_ingest_benchmark.py`.

### Intake ledger

- **Cadence (Kata qwtp).** A writer takes the lock and checks the ledger's *structure*, not its
  contents: the application ID and schema version on every lock, and SQLite `integrity_check` and
  `foreign_key_check` once per process for each ledger file (path, device and inode, so a replaced or
  restored file is checked again; a failed check is never remembered). There is no attestation or
  hand-off in `writer.lock`, which stays empty. A 36,000-request ledger opens in about 0.1 s in a fresh
  process instead of about 1.1 s, and every later lock costs about 10 ms. The O(ledger) pass (every
  request, stage, artifact digest, attempt and replay rule) is `python -m tools.intake.cli audit`
  (`store.audit`), also run by `relocate`. It is read-only, takes no writer lock, reads in keyset pages
  of 5,000 requests in short read transactions (about 0.9 s and 25 MB at 36,000 requests), and raises
  the first `corrupt_*` refusal. Who finds which tamper class: SQLite damage, orphaned rows and a wrong
  application ID or schema version are refused by the first writer or reader of a process; a changed
  request or artifact digest, a stage or attempt that breaks the shape rules, or a rewritten request is
  refused by `audit` and by `progress` (which verifies every page), and is **not** seen by a writer
  that opened the ledger earlier or whose structure is still sound. A writer reads and writes only the
  rows it touches; the ledger cannot reconstruct authority (the catalog and review events are
  authority), so a hand-edited ledger row misdirects work at worst, and `audit` is the check to run
  before an upgrade, a backup or after any unexplained failure.
- **Claim, work, record (Kata 527a).** `runner.run` and `run_batch` no longer hold the ledger writer lock
  across a stage's native work. A run takes the lock three times, each for ledger writes only: to *look*
  (read the stage and decide whether to work it), to *begin* (commit the intent, a `running` attempt and a
  claim in one transaction, so the intent is durable whenever the attempt is), and to *record* (write the
  evidence, settle the attempt and stage, drop the claim). Preparing the intent and running the effect happen
  between them with no ledger lock, so `progress`, a second `ingest` and `qualify` proceed during extraction,
  catalog revisions and file syncs. Measured with `tools/diagnostics/batch_ingest_benchmark.py` (2,000-document
  seed, 100 new synthetic text documents, run back to back on one host against the tree before this change and
  this one; it reports `ledger_lock_*`: holds, held ms per document, share of wall, longest hold): at `batch_size=50`
  the lock was held 73% of the run (16.5 ms per document, longest hold 435 ms) and is held 13% (2.8 ms per
  document, longest hold 51 ms); at `batch_size=1` 83% before and 35% now. Wall time is unchanged within noise
  for one process (the work is the same; what changes is who can run beside it). The one-at-a-time path takes
  the lock 15 (before) to 21 (now) times per document for ledger reads and writes, so use batches. Absolute
  times vary with host load; the shares are the comparison. Documents of the text family are all this
  harness has: the longer a stage's native work (a conversion of seconds), the larger the share released.
  - *Claim.* The `claims` table (one row per stage with an unfinished attempt: `owner`, `lease_until`, and the
    attempt's cycle and ordinal) is additive: a ledger created before it gets exactly that table from the next
    writer to open it (as the correction index was), a stage with no row is unclaimed, and `audit` and the
    request/stage/attempt rules do not read it. A settled attempt has no claim. The owner is host, process ID
    and a per-run nonce; the lease is `runner.LEASE_SECONDS` (15 minutes), counted from the commit that takes the
    claim (the run's injectable clock plus the time elapsed since the run began), not from the start of a slow
    preparation. A run in native work renews its claims every `runner.HEARTBEAT_SECONDS` (a third of a lease) from a
    thread that takes the lock only for that update, so a chunk whose work outlasts a lease is not taken over while
    its process lives; a dead process stops renewing, and its claim is taken over at once by owner liveness.
  - *Pinned intent and backoff.* A run that prepared with no ledger lock looks again under it: an intent another run
    pinned meanwhile is the one the stage runs under (the rival preparation and its failure are dropped, the policy is
    checked again), and a failure is recorded at the clock when it is recorded, so the retry backoff counts from the failure.
  - *One attempt per stage.* A stage whose claim is live (lease not expired, owner not known dead) is skipped:
    `run` returns the stage as it stands (`running`), `run_batch` leaves it out of its chunk, and neither
    charges anything. A claim whose lease expired, or whose owner is a process of this host that no longer
    exists (a kill, or a run of this process that ended without recording), is taken over at once: the
    unfinished attempt is reused and not charged, as before, and the new owner replaces the claim in the same
    commit that looks again. Because a run looks again under the lock before it begins, two processes cannot
    both begin the same attempt.
  - *A process that outlives its lease.* Recording is conditional on the claim still being this run's (owner,
    cycle, ordinal). A run whose stage was taken over finds another owner (or none, the successor having
    settled) and records nothing, success or failure, so a late failure cannot overwrite a successor's evidence
    and the stage ends with exactly one attempt. Its effect may have run a second time; the catalog marker and request ID
    (Kata herq) make that a no-op, never a second record. A lease is long against the 150 s and 300 s
    conversion wall timeouts, so a live conversion is not taken over.
  - *Which stages release the lock.* Extraction, receipt and `catalog-submit` stages, and the whole `run_batch` path, do.
    `standing-review`, `standing-select`, `standing-publish`, `index-build` and `review-append` keep the lock for the
    run (`runner.LOCKED_OPERATIONS`): `standing-select` appends to the shared selection manifest, whose writers exclude
    each other through the ledger lock, a publication must see the manifest it pinned, and a review commit is
    made against a pinned review-event revision. Their stub-transport cost, measured over a six-document
    `qualify` (the model call is made before the stage, outside the ledger): the `events.append` hold has mean 23
    ms and maximum 51 ms, the manifest append mean 8 ms and maximum 10 ms, so releasing the lock there is deferred
    to a follow-up (it needs a stale-revision retry in the stage).
  - *Lock order.* The ledger lock is taken first and the catalog, review-event and index locks inside it or alone; no module of `tools/catalog`, `review_events`, `extraction` or `context_index` imports the intake, so no
    path takes the catalog lock before the ledger lock. With the ledger lock released during the effect the
    catalog lock is now taken with no ledger lock held, which cannot invert the order.
  - *Crash model.* A kill after the begin commit leaves an unfinished attempt with a claim whose owner is dead;
    the restart takes it over at once, uncharged. A kill mid-effect or before the record commit is the same
    state; the effect is completed or found complete by its markers. A kill during the begin commit leaves
    nothing (one transaction). Evidence: `tests/test_intake_claims.py` (the lock is free during prepare and
    effect; live claim skipped; expired claim taken over once uncharged; a process that outlives its lease records
    nothing, for success and for failure; a dead owner taken over at once; a ledger without the table gains it with its data; two
    processes, one in native work; chunk skip, takeover and kill; no native step of an ingest runs under the lock; `qualify` keeps
    it for its stages), `tests/test_intake_batch.py` `CrashInjection` (kills before and after the effect of a
    one-document run, with the lock released).
- The writer lock is polled non-blocking with jitter for at most
  `LIBRARIAN_INTAKE_LOCK_WAIT_SECONDS` (default 30, max 3600; invalid values refuse)
  and the same value is the SQLite busy timeout. Exceeding it, or a transient SQLite
  BUSY/LOCKED during a stage, raises retryable `ledger_busy`; nothing was written.
  `settle` and cohort ingest retry up to three times. `progress` (`progress.read_ledger`) reads the ledger in
  keyset pages of 5,000 requests, each in its own short read transaction, and
  verifies each page afterwards (`store.verify_page`, the same rules `audit` runs), so it cannot hold a read lock across O(ledger) work and its
  memory is a page plus counters. It reduces the ledger to counts per distinct
  request signature and expands only the newest `--limit` items; each page is
  consistent, the pass as a whole is not one global snapshot.
- `progress` keeps its finished summary in memory keyed by the ledger's file identity
  (`file_identity`: device, inode, size, times and SQLite's change counter), `--limit`, the run set and the UTC date,
  stored only when the identity is unchanged from before the first to after the last
  page. A commit, a tampered row or a new UTC day re-verifies in full; the residual
  is that of the catalog receipt (an edit that restores size, times and change
  counter is seen at the next UTC-day check). Digests of requests and artifacts
  already proven are kept by SHA-256 (no raw bytes, no failures) and a hit still
  hashes the bytes in hand and compares the stored digest. Its catalog read never
  writes a receipt (`catalog_store.observed_state`): it trusts a receipt covering this exact file or
  this process's own full inspection today, and an unreadable receipt is ignored, never reported,
  so the full inspection decides; a catalog above `progress.INSPECT_LIMIT` is never inspected and
  is reported `unvalidated` instead (Kata 8as8). `progress-serve` (`progress_serve.Latest`) renders one page at a time, shares the
  result with requests that arrive meanwhile and reuses one younger than a second;
  the report adds finished-attempt rates (1/5/15 min) and attention grouped by
  cause. A 125,000-request synthetic ledger rendered in 11 s and 1.5 GB before and
  renders in 0.15 s unchanged, about 2 s after a commit and 4.5 s cold, at about
  140 MB (`tools/diagnostics/progress_benchmark.py`).
- `progress` counts only correction-chain heads. It reads the set of requests that
  some other request names in `correction_of` once per pass (`SELECT DISTINCT`, no
  per-row probe), still verifies those rows with their page, and leaves them out of
  the funnel, stage matrix, `exceptions`, `retrying`, per-run aggregates, attention
  groups and items and `recent`. They are reported as `superseded` in `overall` and
  each run, and in the text and HTML output, so counts reconcile with the ledger
  (the ledger itself is unchanged). Test: `SupersededTests` in
  `tests/test_progress_scale.py` (a chain of three, one uncorrected block).
- `progress` also leaves out standing reviews that a later review replaced, and counts its
  headline funnel by document (Kata nbta). Before the page scan, `progress.ledger_index` reads
  names only: the first attempt start of each standing policy (`standing-<submission>-<rendition
  12>-<policy 8>`), the `upload-` receipt IDs and the derived `docs` rows. A standing review head is
  superseded for `policy` when the same rendition has a head under a policy first attempted later
  (policy arguments record its hash, not its version, so first use orders them; a never-attempted
  policy is newest), for `rendition` when the `docs` row's current rendition differs, and for
  `submission` when its submission's receipt was corrected; with `correction` these are
  `superseded_by` in `overall` and each run, verified with their page but not counted. Each
  receipt head is one document folded into exactly one state: its receipt until received, then
  its extraction and registration heads (the `docs` heads, matched by exact ID whatever their
  name, when the table exists; otherwise the newest by first attempt), then its review under the
  newest policy, and `mismatch`/`ambiguous` `docs` rows stay so. A document's furthest state is
  `selected`: publication requests do not name the documents they publish, so the publications
  and index sections report publication. The funnel sums to `documents.documents`; document attention groups are formed from the
  deciding request's code. Without the `docs` table the source is `requests` and rendition
  staleness is not detected. Publication requests are reported in `publications`, not as
  documents; request-level counts, rates, attention and `recent` are kept. At 77,000 documents
  and 324,000 requests (60% with an older-policy head) a cold render took 10 s at about 250 MB
  peak RSS against 9.3 s and 150 MB before; a cached render is unchanged. Tests: `DocumentTests`
  in `tests/test_intake_progress.py` (older-policy and old-rendition heads superseded, one count
  per document across extract and register requests, the cached pass agrees, the docs-absent
  fallback, a corrected submission, and a differently named correction the `docs` row names).
- `store.verify` keeps one memo of the previous successful pass keyed by exact
  request bytes and artifact text with the digest they were proven to have, capped
  at `store.MEMO_BYTES` (128 MiB of keys). A hit needs identical bytes and an
  identical stored digest; failures are never cached. Upload planning
  (`upload.records_for`) reads the highest `S`/`D` number from the catalog's
  primary-key index and the IDs promised by `upload-*` requests. Those come from a
  per-process index that, like `store.Heads`, follows the ledger by row id and reads
  only the `upload-*` requests added since its last call (each checked against its
  stored digest and decoded once); another ledger file (device and inode) or a smaller
  highest row id resets it, and a ledger holding more than `upload.INDEX_LIMIT`
  promised IDs falls back to the earlier bounded (65,536) digest-keyed memo scan.
  Staged, retrying, blocked and dead-letter requests keep their IDs reserved.
- `requests` has a partial index `requests_correction` on `correction_of WHERE correction_of IS NOT
  NULL` (Kata 5m1h), so every "who corrects this request" lookup (`docs.repoint`, `_descendants`,
  `store.head`, the cohort and runner head checks) is a search, not a scan of the whole table. A new
  ledger gets it from `DDL`; a ledger created earlier gets the same `CREATE INDEX IF NOT EXISTS` from
  the next writer to open it, inside that writer's lock and after its structure check, as one small committed
  transaction. The schema version stays 1, no row is written, a ledger that already has the index is
  not touched, and a reader or writer that holds the file past the lock wait makes the upgrade a
  retryable `ledger_busy` that a later writer completes. Evidence:
  `tests/test_intake_ledger_scaling.py::CorrectionIndexTests` (query plans, new and old ledger,
  idempotence, no full validation, busy reader).
- Evidence: `tests/test_intake_ledger_scaling.py` (`CadenceTests`: what a writer checks and when,
  alternating writer processes, replaced file, residual; `AuditTests`: every rule, page boundaries, no
  writes, beside a held lock, command line; bounded waits, progress), `tests/test_progress_scale.py` (reference-equal counts across page sizes,
  tamper after a cached render, digest-keyed memo, single-flight), `tests/test_upload_planning.py`
  (including `IncrementalTests` for the row-id index).
- A measured production-sized ledger (about 130 MB, 36k requests) made the
  original 16k/64k-entry caches useless for the in-order walk of `verify`; the
  memo above is the fix (about 0.9 s per pass down to about 0.14 s).
