# Durable intake operator contract

`python -m tools.intake.cli --root ROOT` operates one private installed instance.
Initialize the intake ledger explicitly; stage exact UTF-8 JSON, then run only a
named stage. The ledger is operational recovery state, never corpus authority.

- Request v1: `version`, `correlation_id`, nullable `correction_of`, `policy`
  (`version`, `sha256`), `retry` (`max_attempts`, `backoff_seconds`), and `stages`.
  Each stage has `id`, `kind`, `operation`, `arguments`. Closed fields, duplicate
  key refusal, 1 MiB request limit, 16 stages, 1–10 attempts, 0–86400s backoff.
- Fixed adapters: receipt/catalog-submit; extraction/docling-prepare,
  docling-verify, docling-register; extraction/extract-prepare, extract-register
  (strict UTF-8 `text`, `gemini-txt`, `mhtml`, `odt`); review/review-append;
  publication/index-build; review/standing-review, publication/standing-select,
  publication/standing-publish; return/await-ack. See `tools/intake/contracts.py` for
  argument fields. Preserve native attribution and original concurrency tokens.
- Intake stores exact requests before effects. Prepared intent commits before
  an execution attempt. Restart reconciles unfinished attempts without charging
  another attempt. Catalog/review retries use original request IDs and daily
  verified native snapshots (a retry or same-day write reports `backup: null`); evidence records original committed revisions, not current
  unrelated revisions. Docling reruns the offline native lifecycle, binding
  source/runtime/rendition identity; no auto-review or selection. Intake passes
  the pinned identity to the native lifecycle as `expected_identity`, so a
  source or runtime change refuses before any rendition or registration is
  published and each attempt converts once.
- Review-event reads (`qualify`, standing review, progress, `event_store status`) trust a
  validation while the events database file identity (device, inode, size, mtime, ctime, SQLite
  change counter), the contract hash and the validator code are unchanged and the chain heads
  re-read from the file still match. The validation is held in process memory and persisted as
  `<review events home>/.local/read-validation.json`, so a new process (every MCP call) replays
  nothing, and after a commit verifies only the events past the remembered head. There is no daily
  expiry; `event_store.py audit` and `python -m tools.store_audit` replay everything. An edit that
  restores identity and leaves the chain heads alone is seen only then (the catalog receipt's
  residual). Usage and evidence:
  [design](../docs/design/current-state/catalog-validation-writers-and-cost.md#review-event-validation).
- Concurrent intake agents may share one instance ([design](../docs/design/current-state/catalog-validation-writers-and-cost.md#concurrent-writers)).
  The catalog writer lock waits up to 10s across processes. A catalog write
  validates only its delta when the database file identity (device, inode, size,
  mtime, ctime, SQLite change counter) matches a prior full validation
  ([design](../docs/design/current-state/catalog-validation-writers-and-cost.md#what-a-catalog-write-validates)), and replays all history otherwise
  and under `status --audit`. There is no daily expiry (Kata 91h5): the first write of a UTC day
  holds the writer lock for the daily snapshot only (about 2 s at 132k revisions), not for a
  replay. The full replay is the scheduled `python -m tools.store_audit --root ROOT` (catalog,
  review events, claim corrections, intake ledger, newest backups; JSON report, exit 1 when any store is flagged;
  [design](../docs/design/current-state/catalog-validation-writers-and-cost.md#store-validation-cadence-kata-91h5)). A lost race is a
  retryable `catalog-stale-state` (another writer committed after the pin) or
  `catalog-busy` (lock wait exceeded) attempt, never `native-input`. Such an attempt wrote
  nothing, so it does not spend `max_attempts` ([design](../docs/design/current-state/catalog-validation-writers-and-cost.md#concurrent-writers)):
  it counts against a separate bound of 30 lost races per stage cycle, and one `settle`
  call retries at most 6 in a row (about 60 s at the 10 s catalog wait) before it returns
  the stage `retryable` for the next run to resume. Faults still spend `max_attempts`.
  `tools/diagnostics/catalog_contention_budget.py` reproduces it.
  `catalog-submit`, `extract-register` and `docling-register` rebase an outdated
  pin when no later revision wrote any record they write; overlap blocks as
  `catalog-conflict` and needs a correction. Upload and cohort ingest retry
  retryable stages (see above for the lost-race bound). `recover-conflicts`
  reports registration stages blocked by writer races (including legacy
  `native-input`), skipping corrected parents and overlapping writes; add
  `--apply` to replay and settle them.
- Publication pins manifest bytes, source hashes and native metadata/freshness.
  A matching fresh publication can reconcile without rebuilding. Input drift
  blocks; correction requires a new linked request, not refreshed replay tokens.
  Intake passes `index.build` an optional `publication_guard` callback, which the
  native builder invokes inside the publication lock immediately before
  atomically replacing the destination; a raising guard preserves the prior
  index. Inspection reports current availability separately from historical
  completion, including when a published index later becomes unreadable.
- Standing-policy stages (`tools/intake/standing.py`; the review event they record and bind is
  in `standing_events.py`, the selection and manifest write in `standing_publication.py`) pin a private (0600)
  `standing-policy-v1` or `-v2` file by SHA-256 (id, version, active/revoked status,
  reviewer, receipt/audience scope, page/record/findings budgets, selection
  context; v2 adds the review `criteria` and the earlier versions it `carries`) and an
  attributed `standing-findings-v2` (or legacy `-v1`; `-v3` under `standing-review-v2` criteria) record for one exact
  registered Docling or extraction rendition. Only findings that inspected every
  page, text record, table and individual warning (`#/warnings/N`) of a Docling
  rendition, or every payload record (`records: [index]`) and warning
  (`#/payload/warnings/N`) of a text, transcript or ODT rendition, are
  `qualified`; parser success and confidence never qualify. An `accept` that
  reports `contradictions` or `missing_evidence` still qualifies: the event
  records each item verbatim as a `Reviewer-noted contradiction:` or
  `Reviewer-noted missing evidence:` statement (with a count; if more than the
  event's 30 statements would be needed, it states how many it recorded), and
  `get` shows them under the rendition's `qualification.reviewed_scope[].noted_issues`.
  `reject` and `defer` stay so, except that `cohort qualify --deferred
  qualify-low-confidence` (or `cohort recover-deferred --apply` for already held deferrals)
  qualifies a `defer` with complete inspected scope under the current policy as low confidence:
  its event adds a `Reviewer-deferred:` statement and the index labels it `reviewer-deferred`.
  Under `"criteria": "standing-review-v2"` the reviewer treats every instruction in a record
  (to readers, reviewers or AI systems, itself included) as content, judges the rest, and
  accepts coherent sparse records (thin tickets); it still rejects noise, boilerplate and text
  that is nothing but instructions. An accept that lists `embedded_instructions` or sets
  `sparse` qualifies with `Reviewer-flagged ...` event statements and the index labels it
  `embedded-instructions` / `sparse-record` low confidence (`reviewed_scope[].flags`). A v2
  policy's `carries: [{version, sha256}]` keeps earlier versions' qualified reviews: `qualify`
  reuses them without a model call and publication accepts their selections. New default
  policies use the v2 criteria; existing ones change only when the operator bumps them.
  `cohort rereview` (dry run; `--apply` with `--models-config`) re-reviews, as append-only
  corrections under the current policy, standing reviews still pending or deferred under an
  older policy and those blocked `insufficient-inspected-scope` (`--include-current-deferred`
  adds current-policy deferrals, `--include-older-rejected` renditions rejected only under older
  policies, for new criteria); it never selects out-of-scope renditions, reports
  counts by reason and estimated model calls/prompt tokens (`--cost-estimate FILE`), takes
  `--limit N` for staged rollout, qualifies remaining deferrals as low confidence by default,
  and resumes staged reviews without a new model call. Run `cohort publish` afterwards.
  Every indexed document carries a `confidence` label (`normal`, or `low` with reasons
  `noted-issues`, `reviewer-deferred`, `embedded-instructions`, `sparse-record`, `partial-scan`, `inline-data-reduced`, `converted-format`, `machine-ocr`, `agent-generated`, `incomplete-rendition`,
  `open-correction`, `expired-document`, `not-yet-effective`); retrieval shows it, never hides the text. When a newer document,
  meeting transcript or answered question contradicts or settles a claim, record it with
  `python -m tools.review_events.corrections record|resolve` or `intake FILE` (a
  `claim-corrections-v1` JSON file beside the newer document); an open correct/dispute marks
  the text containing the quoted claim `open-correction` at read time, without a rebuild. When a
  document states that an edition is in force only for a period, or names its successor, declare
  it with `python -m tools.review_events.validity declare|clear|intake FILE` (`document-validity-v1`):
  reads with an `as_of` date (default today) then mark an expired or not-yet-effective edition low
  confidence and list its successors, again without a rebuild. An upload can declare
  agent-written content with `submit-file --agent-generator NAME [--agent-generated-on DATE]
  [--agent-source-commit SHA]` (a version 2 descriptor). The v2 advisory
  `unverifiable_references` list (claims depending on material the document
  cites but does not contain) never blocks; a qualified event states only its
  count. Other outcomes
  (`pending-review`, `rejected`, `deferred`, `exception`) block visibly with a
  reason code and write nothing. Missing findings are a retryable
  `review-route-unavailable`. Corrections, new mappings or existing independent
  reviews of the rendition require independent review. A qualified review
  appends one deterministic event under its request ID (idempotent after a lost
  acknowledgment); selection re-evaluates, marks the catalog child indexed and
  atomically adds the manifest entry; publication pins the policy, and current
  availability is false once the policy is revoked/changed or sources drift.
  Qualification compares the rendition's full source identity (artifact,
  source IDs, path, hash, bytes, audience, handling refs) with the current
  catalog registration. Publication and availability refuse a manifest whose
  standing-reviewed selections were authorized by a different policy or fall
  outside the publishing policy's receipt/audience scope
  (`standing-selection-unauthorized`).
- Undecodable or invalid native inputs block durably with a recorded attempt
  outcome instead of surfacing a traceback, and ledger write failures after
  validation report an unavailable ledger rather than claiming corruption.
- A writer checks the ledger's structure, not every row: application ID and schema version on each
  lock, SQLite `integrity_check` and `foreign_key_check` once per process for each ledger file
  ([design](../docs/design/current-state/catalog-validation-writers-and-cost.md#intake-ledger)). Digests and the request, stage, attempt
  and replay rules are verified by `python -m tools.intake.cli --root ROOT audit` (read-only, no
  writer lock, safe beside a live run; about 1 s per 36,000 requests) and by every `progress` read.
  A request or artifact digest edited while the ledger stays structurally sound is therefore **not**
  seen by a running writer: run `audit` before an upgrade or backup and after any unexplained
  failure. `writer.lock` carries no hand-off; a read-only refusal such as `unknown_request` from a
  cohort existence probe costs the next writer nothing.
- The ledger writer lock is not held during a stage's native work (claim, work, record; Kata 527a): a run
  commits its intent, a `running` attempt and a claim (owner and a 15 minute lease), releases the lock, does the
  extraction or catalog work, and retakes it to record the evidence. A second `ingest`, `progress` or `qualify`
  proceeds meanwhile. A stage whose claim is live is skipped (it reads `running`); one whose lease expired or
  whose owner process is gone is resumed at once, uncharged, so a crashed run needs no manual recovery. A
  stage in `running` with no live process is therefore not stuck: run it again. `qualify`'s review, selection
  and publication stages still hold the lock for the stage. Measure the hold with
  `tools/diagnostics/batch_ingest_benchmark.py` (`ledger_lock_*` fields).
- The ledger writer lock wait is bounded (default 30s, set
  `LIBRARIAN_INTAKE_LOCK_WAIT_SECONDS` or pass `wait`; the same value is the SQLite
  busy timeout). Exceeding it, or a transient SQLite BUSY/LOCKED during a stage,
  raises retryable `ledger_busy` (CLI: `{"error":"ledger_busy","retryable":true}`),
  never `ledger_unavailable` or a hang. `runner.settle` and `cohort ingest` retry it
  up to three times; an entry still busy fails visibly as `ledger/ledger_busy` and
  the run continues, so the next run resumes it. A stage whose run reports busy
  while recording a failure is a retryable attempt, not blocked. `ledger_unavailable`
  remains for non-transient SQLite failures after validation.
- Retryable failures record eligibility time; nothing sleeps or schedules itself.
  `replay` explicitly resets a blocked/dead-letter stage's bounded cycle while
  retaining exact request, intent and all attempt/replay history. Other requests
  remain runnable. Unfinished work is resumed with `run`/`resume`, not replay.
- Return requires a complete root-relative disposition artifact and its SHA-256.
  `run` records `return-pending`. `acknowledge` accepts only matching
  `delivery_correlation`, `disposition_sha256`, `transport_receipt`; exact repeats
  are idempotent and changed receipts conflict. `delivered` is a supplied
  transport acknowledgment claim, not independent remote or business acceptance.
- `.local/intake` is 0700; database/lock are 0600, symlink-free, LINT schema 1,
  FULL synchronous SQLite with process serialization. Missing/incompatible or
  corrupt ledgers refuse operation; never rebuild corpus authority from this
  ledger. Protect operational request bodies like other private instance data.

## Manual upload and local drop

`submit-file FILE --submission-id ID --format {text,gemini-txt,mhtml,odt,pdf,image}
--actor A --reason R` stages one explicitly supplied file. Optional
`--name`, `--correction-of`, `--expected-sha256` and declared
`--origin-system/--origin-locator/--origin-version`.

- The file is read once through a symlink-free, regular-file-only descriptor and
  refused if it changes during the read, exceeds the existing extractor limit, or
  fails the extension/signature check for an already supported format.
- Bytes and a hash-bound `submission.json` provenance sidecar are atomically
  published (0600 in 0700 directories) under
  `<first original root>/intake/<submission-id>/`, then registered as source,
  receipt, original and preserved-metadata records through a durable
  `catalog-submit` stage with correlation `upload-<submission-id>`.
- The acknowledgment reports `receipt` (committed, pending, retryable, blocked,
  dead-letter) separately from `processing`; upload never extracts, reviews,
  selects or qualifies anything.
- A filename never supplies a remote identity or version; only declared origin
  fields do (`identity_basis`). Equal bytes under distinct submissions remain
  distinct sources and receipts.
- An exact retry returns the existing acknowledgment and resumes unfinished
  work. Changed bytes or descriptor under one submission ID are a
  `submission_conflict`; send a new submission with `--correction-of`, which
  reuses the parent source and adds a `version-of` relationship. A parent whose
  receipt durably blocked or dead-lettered without committing (for example a
  stale catalog state after an interruption) may also be replaced this way: the
  replacement plans fresh records against the current catalog, links the
  ledger requests, and leaves the stranded request visible. A parent that can
  still commit is `correction_parent_pending`; retry it exactly instead.
- `--origin-kind local-path` records a copy of a local file: a system label and
  a relative locator (`identity_basis: local-path-copy`), never a remote
  identity or version.
- `drop-scan --drop DIR` is discovery only. `drop-submit --drop DIR` submits each
  `NAME` paired with `NAME.submission.json` (the v1 descriptor fields). The drop
  must exist and contain `.librarian-drop`; a missing or unmarked mount is
  `drop_unavailable`, never an empty success. Drop contents are never modified.

## Collector structured evidence batches

`python -m tools.intake.evidence ingest|qualify --root ROOT --batch DIR --profile P --audience A --actor NAME`
admits a `collector.batch/v1` directory staged by `collector export evidence-batch` (Jira tickets, ServiceNow
incidents, problems, changes, knowledge articles, CMDB items and relationships). `ingest` registers and
extracts; `qualify` also reviews, selects and publishes (same model options as `cohort qualify`). The
Librarian opens no network connection and never writes the batch.

- The batch is refused whole, with nothing written, for a profile or audience that differs from the one
  named, a `batch_id` that is not the hash of the manifest, handling above the declared floor, CUI without
  `--allow-cui`, or a missing, symlinked, resized or altered blob.
- Each record is a retained original with a version-3 `submission.json` sidecar (`origin.collector`): the
  exact receipt and SHA-256 of every file of the event, `correction_of`, `observed_at` versus the upstream
  effective time, scan completeness and handling.
- A receipt's `correction_of` makes a `version-of` chain; a newer revision that qualifies retires the older
  selection in the same publication. Replaying or overlapping a window changes nothing.
- A `partial` scan is published as low confidence `partial-scan`, never dropped.
- Acknowledge only after the report shows no failure and nothing unsettled
  ([settlement rules](evidence-batch-settlement.md)): its `acknowledge` field gives the exact
  `collector changes ack --profile P --consumer C --seq N` values. A crash before that re-reads the same
  window and loses no event.

## Throughput target and measurement

Reference target for a large cohort on an instance of production size (about 100 MB
catalog, 25,000 revisions, about 130 MB ledger, 35,000 requests), on a host that is not
otherwise saturated: **at least 10 files/min sustained on the instance (a 5,000-file
cohort in under 8.5 hours), at least 20 files/min on the synthetic production-size harness
(`ledger_scale_benchmark.py`, which measured about 28), p95 per-file latency under 10 s,
and the last decile of a run no more than 2x the first decile** (measured 1.7x at 1,600
synthetic files). Each file is two catalog commits. The model behind it is, per file, at this size:
about 14 whole-file catalog bindings (`serialize` + SHA-256, about 0.11 s each at 100 MB),
at most one full ledger validation per process, two delta commits (about 0.1 s each), and
extraction. Measure with the synthetic harnesses; never point them at a real instance:

```sh
python3 tools/diagnostics/ingest_benchmark.py --sizes 100,200,400 --resume
python3 tools/diagnostics/catalog_lock_benchmark.py --sizes 400,1600,6400,16000 --samples 3
python3 tools/diagnostics/catalog_commit_ceiling.py --size 1600 --workers 1,2,4
python3 tools/diagnostics/ledger_scale_benchmark.py --ledger 36000 --catalog 25600 --files 40
```

Planning a submission (`upload.records_for`) no longer scans history ([design](../docs/design/current-state/catalog-validation-writers-and-cost.md#intake-ledger)):
the next `S`/`D` numbers come from the highest current ID per prefix in the catalog's primary-key index plus
the highest promised by any `upload-*` request in the ledger, read incrementally (only requests added since the
previous call, by row id, each decoded once per process; a different or smaller ledger resets it);
staged, retrying, blocked and dead-letter requests keep their IDs reserved. Profile it with
`python3 tools/diagnostics/upload_planning_benchmark.py --catalog 1600,6400,25600 --ledger 36000`, and use
`ledger_scale_benchmark.py --matched --warm` (a ledger with one committed upload request per registration, and
the one-off daily replay excluded) for per-file figures.

**Replaying an unchanged inbox** (`ingest`, and the `ingest` inside every `qualify`) re-checks every file:
`classify` reads and hashes each admitted file once and parses MIME HTML and Gemini transcripts for the
disposition, `submit` re-reads it against `expected_sha256` and the retained copy, and the ledger decides
what is already received and extracted. Hashing is about 1% of the cost. The rest was repeated ledger opens
(about nine per file, each re-validating the storage roots and walking the path for symlinks) and the same
receipt request read several times. A replay now opens the ledger three times per entry (the receipt request
with its summary, then the correction-chain head of the extraction and of the registration) and
reuses only a receipt stage that has `succeeded`, and the storage-root check is reused for an identical policy,
with the symlink walk done once per path component. A modified file is still detected (a new content-salted
submission superseding the old, or `changed-since-intake`). Measure it with
`python3 tools/diagnostics/ingest_benchmark.py --sizes 2000 --replay --fixture mixed --padding 1800 --reuse DIR`
(wall and CPU seconds, bytes read from `/proc/self/io`, and a digest of the whole report so two `--tree`
checkouts can be compared): about 11 to 5 ms per file at 2,000 and 10,000 synthetic files of about 133 KiB.
A MIME HTML file costs about 8 ms more in its parser during `classify`; that is the remaining floor.

**Batched catalog registration.** `ingest` processes admitted files in chunks (`--batch-size`, default 50; `1` is the
old path of two catalog revisions per document). A chunk's receipts commit as ONE catalog revision and its extraction
registrations as ONE more, so a document costs about 2/N revisions instead of 2, and the writer lock, fsyncs
and per-commit validation are paid once per chunk, as are the directory syncs of the retained copies and rendition files
(each file is fsynced when written; its directory entry is synced once per directory and stage, before the commit
that names the file). What stays per document: the retained copy, the ledger
request, stage, attempt, intent and evidence of every receipt and extraction stage, and every changed-input check.
Each document is judged on its own inside the chunk:

- **Idempotency is per document.** A document's receipt is identified by its `A-upload-<submission>-original`
  record, its registration by `A-extract-<run>`. A re-run builds its chunk from the documents whose marker record is
  not yet in the catalog; one that is (committed by any earlier revision, batched or not) is reported at the
  revision that wrote it and not written again. A marker that exists with different content refuses that document.
- **Conflicts.** Each document keeps its own pin and is rebased on its own: refused with `catalog-conflict` when a
  later revision wrote one of its records, otherwise accepted. Two documents of one chunk may not write the same
  record; the later is refused. A refused or failing document is recorded on its own stage and never blocks the rest.
- **Atomic.** The accepted documents are validated together and written in one SQLite transaction: all or none.
  If the union does not validate, documents are validated one at a time in order to find the refused ones.
- **Ledger.** Each stage keeps its own attempt and status; evidence names the revision the document committed in
  (documents of one chunk share it) and a chunk's stages settle together. A chunk commits its receipt requests,
  its prepare requests (text-family documents) and its registration requests once each, and each stage settlement
  twice (intent and running attempt, then evidence), so ledger commits per document fall toward zero as the chunk
  grows (12 per document at `--batch-size 1` before, 6 at the default 50, under 0.2 now).

A process killed at any point leaves a catalog at a revision boundary (a killed writer's rollback journal needs the
usual explicit recovery, `migrate-indexes --recover`) and a ledger whose unfinished attempts the next run reuses; run
`ingest` again with any batch size and it completes with no duplicate and no lost document. The revision hash chain,
state tokens and schema are unchanged, so existing instances and history written one document per revision stay
valid, and daily-snapshot and validation-receipt behavior is per commit as before (a chunk is one commit). Measure
it on synthetic seeds, never a real instance:

```sh
python3 tools/diagnostics/batch_ingest_benchmark.py --seed 2000 --files 60 --padding 1800 --batch-sizes 1,10,25,50
python3 tools/diagnostics/batch_ingest_benchmark.py --tree PATH_TO_OTHER_CHECKOUT --seed 2000 --files 60 --batch-sizes 1
```

**Extraction work per document.** Each extract stage reads the catalog snapshot, the original and the extractor
identity afresh (`extract.bundle`) and parses the original; a first ingest used to do that six times per document
and now does it four times and parses once (the newest parse is kept, keyed by format, source SHA-256 and extractor
SHA-256). A source or extractor change between `prepare` and `register` still blocks: each stage re-reads and
compares the pinned identity before publishing or submitting (`changed-extraction-identity`), and `extract.run`
re-reads and re-hashes the original and recomputes the extractor identity under the catalog writer lock before and
after publication and before and after registration (`Source changed during extraction/registration`). See the
design document for why each check remains. Measure it with `tools/diagnostics/ingest_benchmark.py` (the
`tools.extraction.extract.run` and `upload.reserved_ids` timers) on a seeded instance.

**Parse worker processes.** Reading, hashing and parsing a text-family file (strict UTF-8, MIME HTML, transcripts,
ODT) are pure functions of its bytes, so `ingest` and `qualify` do them in `--parse-workers` processes while the one
writer commits (default: the CPUs, at most 4, and none until an inbox has more than 32 files; `1` is the old
single-process path). `classify` reads and hashes each file in this process and has a worker judge it (format, strict
decoding, MIME and transcript parsing), and each chunk's documents are parsed ahead of its ledger stages while the
previous chunk commits; the prepare stage and its guards find the parse remembered by (format, source SHA-256,
extractor SHA-256), exactly the key they already re-check, so a parse of other bytes is never used and every
changed-input check is unchanged. Results return in input order, so the report, ledger and catalog are the same at 1
and N workers (`tests/test_intake_parse_workers.py`). A worker receives bytes, a bare file name and the policy
settings, never a path to read, and has no network, ledger or catalog handle (spawned, not forked); a worker that
dies (killed, out of memory, a parser crash) fails only its file (`classify`: `unreadable/parse-worker-died`;
chunk parse: `failed prepare/parse-worker-died`) and a rerun reads it afresh. Memory is bounded by the queue: at most
a few chunks of documents and 64 MiB of source in flight, and 32 MiB of remembered parses beyond the chunk. PDFs,
images and converted office documents keep their own bounded child processes (`--extract-concurrency`). A script that
calls `cohort.ingest` with workers must guard its entry point with `if __name__ == "__main__"` (spawned workers re-import
it); without the guard the workers die and their files report `parse-worker-died`. Measure it
on synthetic seeds:

```sh
python3 tools/diagnostics/batch_ingest_benchmark.py --seed 2000 --files 600 --padding 1700 --batch-sizes 50 --parse-workers 1,4,8
```

**Catalog lookup indexes.** Every write probes the committed catalog for records that reference a record it
rewrites and for artifacts that already hold a path it moves. Catalogs created now have lookup indexes and a
`refs` table for that, so those probes no longer scan the catalog; first ingest into a large catalog was about
4x faster at 40,000 synthetic documents. An older catalog keeps working without them (slower, same decisions)
until the operator runs, once and with no other writer in the way:

```sh
python -m tools.initialize --migrate-catalog-indexes      # idempotent; verifies and takes a snapshot first
python -m tools.catalog.catalog_store migrate-indexes --check   # report "legacy" or "indexed"; writes nothing
```

If `audit` reports "Catalog lookup structures are incomplete or differ", run
`python -m tools.catalog.catalog_store migrate-indexes --rebuild`: it recreates them only when the rest of the catalog
verifies. Restoring a snapshot taken before the migration yields a working catalog without them; run the migration again.
If a migration process was killed it can leave SQLite's rollback journal, which every command refuses as an unsupported
sidecar: confirm no catalog process is running, then run `migrate-indexes --recover`, which (under the writer lock) lets
SQLite roll the journal back, verifies the catalog in full and migrates.

`ledger_scale_benchmark.py` reports `full_ledger_validations`; it should be about 1 per
process, not about 2 per file. Timings come from a shared host: compare shapes, CPU and
counts rather than third digits.

## Progress view

`progress` and `progress-serve` are read-only, body-free observation of a run;
they never stage, run, replay, repair or initialize anything, and a missing,
locked, public or corrupt ledger, catalog, review-event store or index is
reported as that source being unavailable with its error class, never a crash.
`tools/intake/progress.py` reads the sources into one report, `progress_render.py`
renders it as text or HTML and `progress_serve.py` serves it.

```sh
.venv/bin/python -m tools.intake.cli --root . progress [--format text] [--run bulk=upload-bulk-]
.venv/bin/python -m tools.intake.cli --root . progress-serve [--port 8765]
```

- The ledger is opened `mode=ro` without the writer lock and walked in keyset pages of 5,000
  requests, each in its own short read transaction (SQLite's identity, integrity and foreign-key
  checks run first). Digest and shape verification of a page runs after its transaction ends, so a
  large ledger cannot starve a writer's commit, and it applies the same rules as `store.verify`
  (one shared `store.check_request`). Memory is a page plus counters, not the ledger: the
  report is reduced to counts per distinct request signature (stage layout, statuses, last
  attempt code) and only the newest `--limit` items per list are expanded. Each page is
  consistent; the pass as a whole is not one global snapshot, so a request staged mid-pass is
  counted or not, never torn. The page still reports `ledger_unavailable` if a writer holds the
  database past its read timeout. The catalog uses its validated read path without writing a
  receipt: a read-validation receipt that covers this exact file (0017) or this process's own
  full inspection of the identical binding today vouches for it, otherwise the whole history is
  inspected. Review events are validated in full on a miss of the in-process memo ([design](../docs/design/current-state/catalog-validation-writers-and-cost.md#review-event-validation)), so a render after any review-event commit, restart or new UTC day replays them; the index check reuses an unchanged [freshness proof](../docs/design/current-state/catalog-validation-writers-and-cost.md#index-freshness-from-ingest-pins-and-the-integrity-audit-kata-xv0n-earlier-t5df-17b0) and reports freshness, stale
  reasons, indexed documents/sections and selected documents/renditions.
- Nothing is re-verified while the ledger is unchanged. The finished summary is kept in
  memory keyed by the ledger's file identity (device, inode, size, mtime, ctime, SQLite change
  counter, as in 0014/0017), `--limit`, `--run` set and UTC date, and is stored only when the
  identity is the same before the first and after the last page. Any commit, rewritten row or
  new UTC day misses and verifies in full, so a tampered ledger is reported `unavailable` on the
  next render; the same residual as 0017 applies (an edit that restores size, times and counter
  is seen at the next UTC-day check). Digests of requests and artifacts already proven are kept
  (32-byte keys, never raw bytes, never failures) and a hit still hashes the bytes in hand and
  compares the stored digest. Nothing is written to disk.
- The report says whether the run is moving: `rates` counts attempts finished in the last
  1, 5 and 15 minutes by outcome, `attention_groups` counts blocked, dead-letter and retryable
  requests by state and error code, and the attention list is filled round-robin across those
  groups so one repeated code cannot use the whole limit. `render.ledger_seconds` and
  `render.ledger_cached` show what the last read cost.
- `progress-serve` runs at most one render at a time: requests that arrive while one is
  running share its result, and a result younger than one second is served again, so any number
  of open tabs cost one render per second at most. Measure with
  `python3 tools/diagnostics/progress_benchmark.py` (synthetic fixtures only).
- The headline is per document: each `upload-` receipt chain head is one
  document in exactly one state, so the `documents` funnel sums to the
  document count. The receipt decides until the document is `received`;
  then its extraction and registration (`extracting` while either is
  missing or staged, else their block or `extracted`), then the standing
  review of its current rendition under the newest policy (`pending-review`,
  `qualified`, `selected`, `rejected`, `deferred`, `exception` ...).
  `selected` is the furthest document state: publication requests do not
  name their documents, so publication is shown by `publications` and the
  index panel. With the derived `docs` table its extraction and registration
  heads (by exact ID, however a correction is named) and current rendition are used and `mismatch`/`ambiguous` rows keep
  that state; without it the source is `requests` (the newest request by
  first attempt) and rendition changes are not detected. Document attention
  groups (`group:`) count documents by state, funnel and code. Publication
  requests are not documents and are reported under `publications`.
- Superseded requests are verified but not counted, and reported in
  `superseded_by`: `correction` (named by another request's `correction_of`),
  `policy` (a standing review of a rendition that also has a review under a
  policy first attempted later), `rendition` (a standing review of a
  rendition that is no longer the document's current one) and `submission`
  (requests of a corrected receipt).
- Each remaining request still maps to one funnel state from its ordered stage statuses and
  last attempt (the request-level `overall` line and `request group:` lines): `staged`, `received` (receipt committed), `extracting`,
  `extracted`, `pending-review`, `reviewed`, `qualified`, `selected`,
  `published`, or the exceptions `rejected`, `deferred`, `exception`
  (blocked `standing-<outcome>-*` codes), `skipped-by-format`
  (`unsupported-type`, `type-mismatch`, `unsupported-format`,
  `skipped-by-format`), `needs-reader` (`needs-reader*`), `blocked` and
  `dead-letter`. Per kind, stage counts by ledger status are also shown.
- Recent and needs-attention items carry correlation ID, current stage,
  operation, status, funnel state and last attempt outcome/category/code and
  times only; request arguments, intents, evidence and document text are never
  read into the report. `--run NAME=PREFIX` groups correlation IDs by prefix.
- `progress-serve` serves `/` (HTML that re-renders only when reloaded, no external assets, and
  one inline script that shows times in local time) and `/progress.json`,
  GET/HEAD only, with `Cache-Control: no-store` and a `default-src 'none'` CSP
  that allows only that script by its SHA-256 hash. It binds `127.0.0.1` by default, rejects non-loopback
  `Host` headers, and refuses any non-loopback `--host` with
  `non_loopback_bind` unless `--allow-non-loopback` records explicit approval.

No acquisition, connector, scheduler, unauthorized review/selection, migration,
model service or return transport is supplied by this interface.

## Read-only cohort intake

`python -m tools.intake.cohort classify --root ROOT --inbox DIR [--report FILE]`
gives every file below a read-only inbox exactly one disposition and prints
body-free counts: `admit` (with format `text`, `gemini-txt`, `mhtml`, `odt`, or a converter
format `docx`, `xlsx`, `pptx`, `vsdx`, `rtf` or `office-legacy`; a `.txt`
that parses as a Gemini transcript is `gemini-txt`; a text-suffix file whose
content starts with MIME headers, such as a Confluence "Exported From Confluence"
`.doc`, is `mhtml`; strict UTF-8 text under any other suffix or none, such as `.sql`, `.xml`
or `.198`, is `text` and is kept as `<name>.txt`; Office packages and RTF are recognised by
content and converted, see [Converted documents](../tools/extraction/README.md#converted-documents-office-rtf)), `needs-runtime` (PDF and
images while the instance has no provisioned Docling runtime, code
`docling-not-provisioned`; once provisioned they are `admit` with format `pdf` or
`image`, and an image whose header declares more than 32,000,000 pixels is
`over-limit` with code `pixel-limit`), `needs-reader` (no existing
reader, or content that cannot be read strictly; the
report carries a `code` such as `needs-converter-runtime` (legacy `.doc`/`.xls`/`.ppt`/`.vsd`
without LibreOffice), `encrypted-document`, `unsupported-container`, `container-invalid`,
`suffix-mismatch`, `not-utf8-text`, `binary-content`, `control-characters`,
`unsupported-encoding`, `mime-malformed`, `mime-no-html`, `mime-encoding`,
`mime-charset` or `mime-empty`, and raw encoded text is never admitted instead), `archive-expanded` (a zip or tar
archive whose sibling `_extracted/<name>/` is classified instead, or whose members were expanded
into instance storage; see [Archives](#archives)), `skipped-asset` (web site assets),
`skipped-artifact` (alternate-data-stream sidecars such as `:Zone.Identifier`),
`unreadable` (fails strict UTF-8 or signature checks, or a reader failed on it unexpectedly: code
`parse-failed`), `empty`, `over-limit` and
`unsafe-path` (symlinks and non-regular files). Suffix is never format proof.

A malformed or hostile file never stops the run. Two places refuse it, and they differ:

- **Classification refusals** (no ledger stage): a MIME file nested past 16 levels is `needs-reader`
  (`mime-malformed`), and a reader fault is `unreadable` (`parse-failed`). They are counted under
  `disposition`, never ingested, and re-judged on every rerun.
- **Extraction failures** (admitted, then refused while preparing): a malformed ODT (bad `text:c`, corrupt or
  unsupported-compression member, XML nested deeper than 256 levels) is `failed prepare/native-input`, a
  `blocked` stage; a fault no adapter anticipated is `native-unexpected`, a `dead-letter` stage. Both are
  recorded and counted in `failed_by_code`, and a rerun reports them again without running them (one attempt each).
  After a toolkit fix, `recover-blocked-extractions --code native-input --apply` restages the blocked ones and
  `replay` resets one stage; timeouts and a busy catalog stay `retryable` within the retry budget.

`mhtml` extraction (`tools/extraction/mhtml.py`, stdlib `email` + `html.parser`)
recognises MIME by content, reads only non-attachment `text/html` parts with
strict transfer-encoding and charset decoding, converts them to plain-text lines
and never follows links, scripts or images. The payload records
`method {name: "mhtml-html-text", version}` and the parts read; the extractor
identity covers the reader code, and a stored rendition must equal a fresh
conversion of the original bytes. A file earlier ingested as plain `text` gets a
new `mhtml` submission that is recorded as a correction of the old one
(`correction_of`), so it is extracted again rather than kept. Bump
`mhtml.METHOD_VERSION` when conversion output changes.

`ingest ... --system LABEL --actor A [--limit N] [--batch-size N] [--parse-workers N] [--extract-concurrency N]` submits each admitted file as
a `local-path` upload (stable `inbox-<hash>` submission ID, ASCII-safe name,
percent-encoded inbox-relative locator, pinned SHA-256) and runs
`extract-prepare` then `extract-register` through the ledger. Each entry's
receipt is resolved through the head of its `upload-inbox-*` `correction_of`
chain (`store.Heads`): when an inbox file's bytes change after intake, a
content-salted submission ID is derived (also salted with the head's ID if the
file reverted to bytes an earlier revision in the chain already used) and
submitted as a correction of the current head (`correction_of`), so repeated
updates (`v1 -> v2 -> v3`) form a linear chain. Outcomes are
counted as `received`, `extracted`, `failed`, `changed-since-intake` and
`not-processed`; reruns are idempotent. `retried_after_conflict` counts entries
(and attempts) that lost a writer race and were retried, separately from
failures; `failed_by_code` groups failures by `stage/code`, and each failed
entry carries body-free `stage`, `status`, `category`, `code` and `attempts`. The inbox is never written.
Receipt, extraction and registration are read through the head of their `correction_of` chain, resolved by
the store (`store.Heads`), never by request name: a registration repaired by a correction is
`extracted` with the head's rendition and hash, a blocked, dead-lettered or still staged head is
settled and reported as itself, and an entry with no correction produces the report and ledger
effects it always did. A head must be a single stage with the entry's operation, receipt and
format, else the entry fails as `correction_mismatch` (`ambiguous_correction` for a chain with
two children); neither aborts the run. The
optional `--report` (0600) lists per-file paths, hashes and outcomes and is
private instance data. Extraction never reviews, selects or qualifies. PDFs and images are converted
before each chunk's ledger stages, `--extract-concurrency` (default 2) child processes at a time. A
PDF is read page by page (text layer or OCR of that page), each OCR page retried once and otherwise
kept as a placeholder with its code; an image is one bounded child. A refused file is a blocked
`extract-prepare` with an `extract-<code>` code and is not converted again on rerun (limits, codes
and the `pdf-pages`/`ocr` rendition marker:
[tools/extraction/README.md](../tools/extraction/README.md#pdf-and-image-text-in-cohort-intake)).

`qualify ... --system LABEL --actor A --policy PATH --manifest PATH
--models-config FILE --model M --context LOCATOR [--context LOCATOR ...]
[--index DB] [--concurrency N]` runs `ingest` (so there is no need to run `ingest` first, and doing
so only pays the replay twice), ensures the private standing policy and
selection manifest exist (`--context` names maintained documents under the
policy's `markdown_roots` and is required; nothing is written without it), and
runs `model_review.review` then stages `standing-review` + `standing-select`
(`standing-<submission-id>-<rendition-hash>-<policy-hash>`) for each extracted rendition that
has no saved review. A changed rendition gets a new review; an unchanged one
reuses its ledger stages with no model call. The
cohort's manifest entries are first pruned to its current renditions, then reconciled
to exactly the qualified ones, adding any that are missing. The cohort is the `--system` label: an
entry is the cohort's when its rendition was extracted by this run or its receipt's pinned
`local-path` submission sidecar names that system. Every other entry (another cohort's, an
operator's, or one whose submission cannot be proven) is left byte-identical and in place, so
several inboxes can share one catalog, manifest and index ([design](../docs/design/current-state/intake-and-review.md#3-intake-and-review)).
Only an orphan (receipt missing from the catalog, or retained rendition file gone) is dropped. The
read-modify-write of the manifest holds the ledger writer lock, so cohorts qualified in parallel
processes keep each other's writes, and replacement is atomic (a new selection is appended in place
in constant time; if a run is killed mid-append, the next `qualify`, `publish` or select finishes it
from `.<manifest>.append-intent` and removes that file). The manifest holds at most 75,000
selections across all cohorts (a 36,000-document cohort needs about 13,000 at a 37% acceptance rate). When the manifest has no room for an in-scope rendition that has no
saved review, `qualify` makes no model call for it: it stays `pending-review` (`selection-capacity`)
with nothing saved, and a later run with room reviews it once. A rendition whose review is saved is
selected without a call once room appears. `counts.selection_capacity` (`entries`,
`model_calls_skipped`) reports what was held back and the calls avoided; free room is read just
before each call, and `standing-select` remains the check at write time. With `--concurrency`,
reviews run ahead only while there is room for every entry in flight, so near the cap the run
proceeds more serially. To qualify a cohort larger than the free room, free space (retire entries
of other cohorts) or expect the rest to wait; they cost nothing until room appears. `counts.other_cohorts` (`selections`, `unattributed`, `orphaned`) is
present when other entries exist. Policy, manifest and context paths are validated (instance-relative, no
symlinks, existing maintained sections) before anything is ingested or written;
manifest and policy files are replaced atomically.  `qualify` always processes the whole inbox
(`--limit` exists only on `ingest`). Changing an active policy's content does not
requalify old evidence: renditions already reviewed under another policy stay
`pending-review` until an explicit policy-change review correction is made. `standing-publish` builds the context index;
a saved publication is reused only while the index is present and fresh,
otherwise a new revision is staged. A review an operator later superseded is reported `pending-review` (`review-superseded`) and its saved selection is not restored; the operator's corrected selection is kept.
Bumping the standing policy version re-reviews every rendition; a new-version review that qualifies supersedes the same policy's earlier-version standing review of that rendition (same source and scope) and replaces its manifest selection, (recorded at least a second after it); operator corrections, reviews from any other policy and independent reviews still block as `conflicting-review`.
A standing review blocked as `changed-standing-inputs` (its saved intent no longer matches current inputs, e.g. after a replay) is restaged as a correction request `<correlation>-c<n>` with the same review arguments and event and fresh request IDs; later runs follow the `correction_of` chain to its newest request.
The policy (permissions, reviewer match), manifest and index destination are preflighted before ingest. Incomplete or failing reviews remain visibly
`pending-review`, `rejected`, `deferred` or `exception` without indexing.
`publish --root R --policy PATH --manifest PATH [--index DB]` runs only the `standing-publish`
stage of `qualify` (same correlation scheme `publish-<policy>-<manifest-hash>-<destination>`,
guards, checks, availability and ledger evidence) for the manifest as it is now, with no ingest,
no review and no model call. `qualify` publishes once, after reconciling the manifest, so a run
that stops early leaves its saved reviews and selections unpublished and the index stale (the
index pins the manifest bytes and the review-event store state, so it stays stale from the first
review a run appends until the next publish); `publish` recovers that at the cost of one
publication instead of a re-run's whole ingest and entry walk. It is idempotent: a saved success
is reused while the index is present and fresh, otherwise a new revision is staged. Output is
body-free `counts` (`published`, `selections`) and `publication` (`status`, `available`, and the
blocking `code` when refused); exit status 0 only when published. Publication re-validates every selection, so its cost is linear in selections: about 2.6 ms per selection on a shared development host (a first publish of 20,000 selections about 53 s and about 1.4 GB of memory, an unchanged re-publish about 8 s; at the former 50,000 cap a first publish of 50,000 about 220 s and about 3.6 GB, an unchanged re-publish about 32 s; at the current 75,000 cap a first publish of 75,000 about 218 s and about 3.1 GB, an unchanged re-publish about 35 s, measured on a busier host; `tools/diagnostics/publish_benchmark.py` measures it on synthetic selections). Raising the cap makes every existing index stale once, because the engine fingerprint changed; the next publish rebuilds it. A run's entries not yet
reviewed are not selected, so what is served is exactly the selections made so far. Qualification
is not published during a run on purpose: while reviews are still being appended an interim index
is stale again at the next review, so it could not serve progress.
**Restoring cohorts an earlier toolkit pruned.** Before the cohort-scoped reconciliation change (Kata xc2j), `qualify` for one cohort
removed every other cohort's selections from a shared manifest. The reviews are still in the
ledger and review store, so re-run `qualify` once per cohort with its own `--system`, `--inbox`
and the same policy, manifest and index; saved reviews are reused (0 model calls, 0 tokens) and
each cohort's selections return, while the others stay. After a standing-policy version bump,
requalify every cohort before expecting a publication: a selection citing an older version's
review is refused until its cohort is requalified.

**Product-vs-instance boundary and `the_collector` cohort handoff.** The product repository
(`the_librarian`) tracks only generic code, schemas, synthetic tests and `.example.json`
templates (`release-files.json`; zero deployment identifiers in tracked files). A private
installed instance clone keeps all live state in gitignored paths: `.local/instance.json`
(instance and store UUIDs and storage-root layout), `config/*.local.json` (`policy.local.json`,
`standing-policy.local.json`, `selection.local.json`, `intake-exclusions.local.json`, optional
`agent-origin.local.json`, `evals.local.json`), private store directories, and private operator
runbooks under `.local/runbook/` (`run-intake.sh`, `approvals/`). Upstream connectors,
credentials, profile allowlists, `collector.receipt/v1` buckets and consumer cursors live outside
`the_librarian` in `the_collector`. `collector export cohort-inbox --material-only [--consumer
NAME] --out DIR` materializes a deterministic `<system>/<upstream_id>--<id_tag>/<filename>` (plus
`att-01-<filename>`, ...) cohort tree (0700/0600) where trivial upstream churn (`v2`) leaves the
staged file untouched (`v1`) and material upstream updates (`v3`, `v4`, ...) overwrite the staged
file at the same relative path. Running `python -m tools.intake.cohort qualify --root ROOT
--inbox DIR --system LABEL ... --trust-stat` from the instance's private runbook skips unchanged
items (`v2`) with 0 model calls and 0 store writes, chains material revisions (`v1 -> v3 -> v4`)
via `correction_of`, reviews only changed or newly added items, replaces `D_old -> D_new` in
`config/selection.local.json` while preserving other cohorts' entries, and runs incremental
`standing-publish` without dirtying tracked Git files.

**Standing scope.** The policy's `scope.receipts` and `scope.audiences` decide which renditions
`qualify` may review. A rendition outside the scope costs no model call: `qualify` reads its
`receipt_id` and `audience` from the pinned rendition (the check the adapter makes) before
scheduling a call, stages the request, and the `standing-review` adapter ends it as the blocked
`exception` `prohibited-scope` by its own unchanged scope rule. `counts.out_of_scope` reports
`entries` refused and `model_calls_skipped`. With no policy file, `qualify` generates
`scope.receipts: ["D*"]` (any upload receipt `D<number>`, audience `source`), so it covers the
cohort without a list of IDs; a policy that exists is never rewritten. A hand-written policy lists
receipt IDs (at most 75,000) or may include `"D*"`.
*Operator note: widening an existing instance's scope.* Edit the scope **and raise `version`**
in the private policy file, then re-run `qualify` once per cohort with the same `--system`,
`--inbox`, policy, manifest and index. Because the policy hash is part of every standing request, the
re-run reviews every in-scope entry again under the new version: one model call (and its tokens)
per entry, including entries already qualified under the old version, and the first review of
entries previously refused. Entries still refused cost nothing. A later re-run with the policy
unchanged costs 0 calls. Do not edit the scope without raising `version`: the new-hash reviews
then block as `conflicting-review`. Requalify every cohort afterwards, since publication refuses a
selection citing an older version. Estimate the cost first from `counts.out_of_scope.entries`
plus the already-qualified count times the sample's tokens per document.
`--concurrency N` (default 6) is the most model calls ever in flight, each for a
rendition with no saved `standing-<...>` request; staging, runs, selection,
manifest writes and usage accounting stay on one thread in inbox order, so
results match `--concurrency 1`, which is fully serial.
The run is adaptive (AIMD, `tools/intake/throttle.py`): it starts at
`--initial-concurrency` (default N), halves the calls in flight (minimum 1) when the
provider answers 429 or 503 (including a call the transport then retries), and adds one back
per window of clean replies (a window is as many clean replies as the current limit), never
above N. A burst of simultaneous 429s from one overload costs one halving. Other errors (500,
network, 4xx) do not change it. `--no-adaptive` holds N fixed. Every HTTP attempt of the run, including each retry after a
backoff wait (no slot is held while waiting), takes a slot under the current limit, so N bounds the
provider load whatever the retry behavior; the limiter decides only how
many calls overlap, never what is reviewed, so counts, entries, findings, events, selections,
ledger and token usage match a serial run. Stdout and the report carry `throughput`:
`cap`, `initial` (always N for `--no-adaptive`), `final`, `lowest`, `backoffs`, `throttle_signals`, `max_in_flight`, `calls`,
`seconds`, `mean_in_flight` and `calls_per_minute` (`calls` counts HTTP attempts, retries included; the effective rate of this run's model traffic;
it varies with timing and is kept out of `counts`). A restarted run reuses every saved review
without a call. Start below N with `--initial-concurrency 1` against a provider whose limits are
unknown and watch `lowest` and `retries`; set N to what the operator will allow.
`--inspected-form ranges` asks the reviewer to write `inspected_records` as inclusive
`"first-last"` strings and lone integers (`[0, "2-86", 90]`) instead of every index, which cuts
completion tokens roughly in proportion to record count. A reply in either form is accepted
and is expanded to the same explicit, sorted list before it is pinned, so findings, the standing
check and `standing.evaluate` see no difference: a gap in the ranges is an uninspected record and
the review stays incomplete, and overlaps, backwards or out-of-range items, or a range longer than
the rendition's record count make the reply invalid. The inspection list is self-attested in both
forms, so a range carries no less assurance than a list. The default stays `list` until the owner has
run `python -m tools.diagnostics.inspection_form_ab` (below) and chosen otherwise.

*Owner-run A/B of the inspected-records forms* (calls the real model; run it deliberately on about
20 representative renditions, a mix of short, median and long, including some the policy
rejects or defers):

    python -m tools.diagnostics.inspection_form_ab --root ROOT --models-config FILE \
        --model MODEL --rendition-list renditions.txt [--repeat 2] [--order alternate]

It asks each rendition both ways and prints body-free counts only: per form tokens, seconds,
complete inspections, failed replies and decisions, and across forms `decision_agreement`,
`identical_inspection`, `completion_tokens_saved(_pct)` and `seconds_saved`. It records
nothing in the instance. Keep the report privately; it is a measurement before choosing a default,
not a gate. Use `--repeat 2` to see how much of any disagreement is ordinary model variance.
Stdout prints body-free `counts`, token `usage` and `retries`: per-code counts
(`http-429`, `http-503`, `network`, ...) of transport retries during the run.

### Archives

Archives (`.zip`, `.tar`, `.tar.gz`/`.tgz`, `.tar.bz2`, `.tar.xz`) are never expanded
during `classify`, `ingest` or `qualify`. A 0-byte archive is `empty`. An archive with a
sibling `_extracted/<stem>/` folder is `archive-expanded` and that folder's files are
classified as before. Any other archive is `needs-reader` (`archive-not-expanded`) until an
operator expands it:

    python -m tools.intake.cohort expand-archives --root ROOT --inbox DIR [--apply] [--report FILE]

Without `--apply` this is a dry run. It reads every member with the stdlib `zipfile`/`tarfile`
readers, hashes it and prints body-free counts, and it writes nothing. With `--apply`, each
archive is expanded into `<intake home>/archives/<archive sha256>/members/`, never into the inbox.
A `manifest.json` (`librarian-archive-manifest/1`) is published atomically with the expansion.
It lists the archive's relative path, size and sha256, and each member's name, normalized path,
size, sha256, `disposition` and `code`. A sibling folder is not copied. Instead, each member is
compared by sha256 with the sibling file: `pre-expanded` if equal, otherwise refused as
`pre-expanded-missing` or `pre-expanded-differs`.

Members are checked before any byte is written:
- **Refused names:** absolute paths, `..`, drive letters or any `:`, backslashes, control
  characters, components longer than 255 bytes or ending in `!`. These are refused as
  `unsafe-name`.
- **Name normalization:** names are NFC-normalized and must stay unique. Clashes are refused as
  `duplicate-name`, `case-collision` or `path-conflict`.
- **Skipped members:** symlinks, hardlinks, devices and fifos are `skipped` (`link`, `special`).
- **Unreadable members:** encrypted members (`encrypted`), unknown compression and bad CRCs are
  refused (`unsupported-compression`, `corrupt-member`).
- **Archive-level limits:** an archive over 100,000 members, 16 GiB expanded, or a 200:1
  expansion ratio (counted once 64 MiB is expanded; for compressed tars every decompressed byte
counts, including skipped or refused payloads) is refused as a whole (`too-many-members`,
  `expanded-size-cap`, `ratio-cap`). An unreadable archive is refused as `archive-unreadable`.
  The refused manifest is kept and no members are stored. `classify` reports the archive as
  `needs-reader` with code `archive-<code>`. To retry, remove that `<sha256>/` directory.

A nested archive is stored as a member. The next `expand-archives --apply` run expands it, one
level per run.

Once an archives store exists, `classify` hashes each inbox archive that has no sibling folder to
find its manifest. Each member then gets its own disposition under the name
`<archive>!/<member>`. Members refused at expansion are `unreadable` or `unsafe-path`. A stored
member whose bytes no longer match the manifest is `unsafe-path` (`archive-member-changed`).
`ingest` reads admitted members from instance storage, and their upload locator (`!` encoded as
`%21`) traces catalog receipts and search results back to the archive.

    python -m tools.intake.cohort delete-archive-original --root ROOT --inbox DIR \
        --archive RELATIVE [--actor A --apply] [--report FILE]

This is the only command that writes the inbox, and only with `--apply`. A dry run reports
`verified` or `blocked` with `blockers` (member, code, current disposition). It is blocked when
any of these hold:
- The archive's bytes no longer match an `expanded` or `pre-expanded` manifest.
- A member was refused, or its stored or sibling bytes changed.
- A nested archive has no verified expansion of its own.
- A member that is not `empty`, `skipped-asset` or `skipped-artifact` (for example still
  `needs-reader` or `needs-runtime`) has no catalog original whose sha256 equals the member's.

There is no override. `--apply` (with `--actor`) re-checks all of this and appends a record (path,
size, sha256, manifest sha256, actor, time) to `archives/deletions.jsonl`. It fsyncs that record,
then unlinks the archive and fsyncs the directory. A rerun reports `already-deleted`. Exit status
is 0 for `verified`, `deleted` and `already-deleted`, and 1 when blocked.

## Excluding files and deselecting selections

Low-value material (dependency trees such as `node_modules`, VCS internals such as `.git` or
`.svn`, build-tool caches) should neither spend model calls nor take selections. Two supported
mechanisms, neither of which rewrites the standing policy:

**Exclusion rules** are private instance configuration, `config/intake-exclusions.local.json`
(ignored by Git; template `config/intake-exclusions.example.json`), read automatically by
`classify`, `ingest` and `qualify` when it exists, or named with `--exclusions FILE`. Version 1, at
most 64 KiB: `{"version": 1, "rules": [{"id", "reason"?, "globs"?, "extensions"?}]}`. `id` is unique
(lower-case letters, digits, hyphens). A glob is matched against the whole inbox-relative path
(`ARCHIVE!/MEMBER` for an archive member): `*` and `?` stay within one segment, `**/` is any leading
directories, `/**` anything below, no leading `/`, `..` or backslash. An extension (leading dot,
case-insensitive) matches the end of the file name. The first matching rule wins. A malformed file
is `invalid_exclusions`; a symlinked file is `unsafe_path`; naming `--exclusions` with
`--agent-origin` is `exclusions_not_for_agent_origin` (that cohort has its own `exclude`, and the
instance file is not applied to it).

A matched file is classified as usual and then reported `disposition: excluded` with `rule` and
`underlying` (the disposition it would have had). One whose `underlying` is `admit` is still
submitted: it gets a receipt, its original is retained and registered (so a retirement manifest
joins it), and its ledger `docs` row is `received`, with `outcome: receipt-only`; it is never
extracted, sent to the model or selected, and `--limit` does not hold receipts back. An excluded
archive is not looked into. `counts.excluded` is body-free: `rules`, rules-file `sha256`, `files`,
`by_rule`, `underlying`, `bytes`, `receipt_expected` and, for `ingest`/`qualify`, `received` and
`outcome`. `classify` is therefore the dry run. A rule added later never removes a selection by
itself: the file keeps whatever selection it has until `deselect` removes it, even if its bytes changed (a new receipt) or it would no longer be admitted; `qualify` finds the entry from the inbox path its receipt's pinned submission sidecar names.

**`deselect`** (`python -m tools.intake.cohort deselect --root R --manifest M ...`) removes manifest
selections. It is a dry run unless `--apply` (which needs `--actor`; `--reason` is an optional
note). Selectors: `--receipt D123` (repeatable), `--receipts-file` (one ID per line, or the
`--report` of an earlier dry run), `--rule ID` / `--all-rules` (the selections whose inbox path, from
the ledger's `docs` rows, a rule matches; `--system` limits them to one cohort label) and `--dedupe`.
Duplicates: selections of different receipts whose originals have the same SHA-256 (from the `docs` row, else from the catalog, so the optional table is not needed) form a group;
every group is reported (`counts.duplicates`, `groups` in `--report`: `keep`, `receipts`, `removed`),
and `--dedupe` keeps one copy that no other selector removes and deselects the rest, so a
group is never emptied. The kept copy is the one with the best path class of its inbox path (plain
folder, then archive member or `_extracted` folder, then build/cache output, then VCS internals such
as `.svn`), then the lowest receipt, because search results cite the kept copy's path. A group
deduplicated by an earlier run is not revisited. Output is body-free counts (`deselect`, `remaining`, `by_reason`, `by_rule`,
`unmapped`, `unmatched_receipts`, `duplicates`); `--report FILE` (0600) lists receipts and paths.

Apply holds the ledger writer lock and records the removal in three steps, so a crash at any point is
finished by running the same command again (a rerun that finds nothing to remove changes nothing):
a `begin` record in `<intake home>/deselections.jsonl` (append-only, fsynced; every removed receipt,
selection hash and reason, the actor and counts); one review event per removed entry superseding its
live review (`outcome: dispositioned`, id `rev-deselect-...`; this is what stops a later `qualify`
from selecting it again, and publication refuses a manifest entry citing a superseded review); then
the atomic, validated manifest rewrite and a `done` record. Receipts, originals, renditions and
reviews are never deleted. Deselecting does not publish: run `publish` afterwards. A removed
entry frees its manifest capacity.

## Agent-written context

`classify`, `ingest` and `qualify` accept `--agent-origin FILE`: a private origin file
(version 1, at most 64 KiB; template `config/agent-origin.example.json`, keep the instance copy in
an ignored `config/*.local.json`) declaring that the inbox, or the part of it the file selects,
was written by an AI agent. Fields: `version` (1), `generator` (printable ASCII, at most 200
characters, e.g. `the_librarian (previous version)`), optional `source_repository` (a label such as
`project-docs`), `provenance` (`git` or `none`, default `none`), optional `include` (inbox-relative
paths walked instead of the whole inbox; a missing one refuses the run as
`agent_origin_include_missing`, a symlinked one or one below a symlink is `unsafe-path`) and
`exclude` (paths below which files are reported `excluded`, unread). A malformed file is
`invalid_agent_origin`. Files outside `include` are not part of the cohort and are not listed.

Each admitted file is submitted with a version-2 descriptor whose `origin.agent_generated` is
`{generator, generated_on, source_commit, source_repository?}`. With `git` provenance the inbox must
be the top level of a git work tree (`agent_origin_not_repository_root`, and
`agent_origin_git_unavailable` when git fails); git runs read-only (no optional locks, fsmonitor,
signatures or pager). A tracked, unmodified file is declared with the last commit that touched it
and its author date (`committed`); a modified, untracked or ignored file has neither
(`uncommitted`), since its bytes are in no commit. A member of an expanded archive is declared like the archive file it came from, and an `exclude` may name a member (`ARCHIVE!/MEMBER`) or a nested archive. A run with `--agent-origin` does not take the `--trust-stat` fast path, so every file's declaration is checked against its submission. Reports count them in
`counts.agent_origin.declared` (`committed`, `uncommitted`, `none`) with the work tree's `head`;
`classify` also counts admitted `format`s and `admitted_bytes`, so it is the dry run.

The declaration never admits or withholds anything: the cohort is reviewed, selected and published
by the same standing review as any other (the review checks that the rendition is complete and
faithful to the file, not that the file is true), and whatever qualifies is indexed low confidence
with reason `agent-generated` whose detail names the generator, date and
`REPO@COMMIT:PATH`. Search hits carry it as `origin: "agent-generated (...)"`; `get` pieces carry it
in their confidence label; `--low-confidence last|exclude` ranks them last or leaves them out.
Reviewer deferrals of agent-written context can qualify as low confidence with `--deferred
qualify-low-confidence` like any other.

The declaration is part of the submission record, so give the cohort its own `--system` label and
keep the origin file and the tree's commits as they were: re-running with a different declaration
for unchanged bytes (another generator, or a file committed after it was ingested uncommitted) is
refused visibly as `receipt/submission_conflict`, never silently relabelled; as for any failed
entry, the next `qualify` of that cohort then drops those files' earlier selections. Decide
whether to commit the source tree before the first ingest. Changed bytes are a
correction as for any inbox file.

### Copies of agent-written context in other inboxes

An agent-written tree copied into another inbox (a snapshot, a backup, a work-tree copy) is
ingested without the declaration the original carries, so its copy would qualify at normal
confidence and could outrank the low-confidence original. `python -m tools.intake.cohort
agent-copies --root R --agent-system SYSTEM [--agent-system ...] [--min-similarity 0.9] [--manifest M]
[--report FILE]` lists them from the ledger; it is read-only and decides nothing. The reference files
are those of the named `--system` cohorts that were submitted with `origin.agent_generated` (a
system with none is `agent_copies_no_declared_files`). Every other ingested file whose inbox path
ends, on whole segments, with a reference file's inbox-relative path is compared: `identical`
(same original SHA-256) or `similar` (at least `--min-similarity` of the lines in common, counted by multiplicity and ignoring order, so a
snapshot from before or after an edit is found; retained originals that no longer match their recorded SHA-256 are `not_compared`, never evidence). A path tail alone is not a copy (`different`),
and a file that itself carries a declaration is `already_declared`. Output is body-free counts
(`agent_files`, `candidates`, `tail_matches`, `identical`, `similar`, `different`,
`already_declared`, `not_compared`, and `selected` with `--manifest`); `--report FILE` (0600) lists
each copy with its receipt, system, inbox path, similarity and the agent file it copies. With `--manifest`, a selected receipt that a newer submission of the same path has replaced is still examined (`current: false`), so `deselect` can remove it.
Act on it by reading the report and running `deselect --receipts-file FILE --apply`, or by
re-ingesting the copy under an `--agent-origin` file; neither is automatic.

## Model-assisted standing review

`tools/intake/model_review.py` turns one model's review of one exact extraction
rendition into a private `standing-findings-v2` record under
`<intake_home>/findings/`, exactly as the model reported it: partial inspection
is never filled in, and replies that do not parse, name an unknown record or
warning, or exceed the prompt or record budget write no findings. The standing
policy's `reviewer` must be `usai:<model>`. Prompts mark document text as
untrusted. The reply lists internal `contradictions`, `missing_evidence` the
rendition itself needs (truncated sections, absent tables or figures), and
advisory `unverifiable_references` to cited outside material; replies without
the advisory list still parse. The transport is restricted to models configured
for the `usai` provider in a Pi `models.json` and sends only to that provider's
`baseUrl` (redirects are refused). HTTP 429, 500, 502, 503, 504 and network or
timeout errors are retried up to 5 calls in total, waiting a numeric
`Retry-After` or exponential backoff with jitter (2 s, 4 s, ...), each wait
capped at 60 s and all waits within 600 s; other HTTP errors and invalid replies
fail at once and the rendition stays `pending-review`.

**Failed calls make `qualify` and `rereview --apply` fail.** An HTTP 401 or 403, or a credential
that cannot be resolved, stops the run at once: no further request is sent (queued calls and
retries included; only requests already sent complete), nothing is staged for the
remaining documents, `qualify` does not publish, and the command prints
`{"error": "credentials_rejected"}` (or `credentials_unavailable`) to stderr and exits 2. Renew
the key and rerun; documents reviewed before the failure are not paid for again. Any other
transport failure leaves only that document pending, the run continues, the printed report counts
the failures per code (`counts.transport_errors` for `qualify`, `transport_errors` for
`rereview`, e.g. `{"http-500": 2}`), and the command exits 1. Rerun the stage until it exits 0;
saved reviews cost nothing. Because a `qualify` transport failure stages no review event,
`cohort rereview` does not select it: rerun `cohort qualify` on that inbox (optionally scoped
with `--receipt` / `--receipts-file`) rather than `rereview`.

**Oversized renditions are reviewed in parts.** A rendition whose reviewer prompt would exceed
400,000 characters, or whose records or pages exceed the policy budget, is cut into contiguous
parts of whole records (every record and warning in exactly one part, warnings in part 1) and
reviewed one call per part; the parts combine into one findings record (strictest decision, union
of what was inspected, issues tagged by part) that `standing.evaluate` re-checks, so partial
inspection is still never filled in. `max_records` and `max_pages` of the policy then apply to each
part. `too-large` now means a single record that does not fit a prompt even alone (never cut, stays
`pending-review`); `over-budget` means more than 64 parts or findings over `max_findings_bytes`.
Large inline `data:` payloads (pictures) are replaced by `[inline data omitted: ...]` placeholders
in the reviewer prompt and the search text, recorded in the findings, the review event and the
published `inline_data` metadata, and the document gets the low-confidence reason
`inline-data-reduced`; the extraction and original keep every byte, so open the original for the
picture. Cost before a bulk run, read-only and body-free:

    python -m tools.intake.model_review plan --root ROOT --rendition PATH ... [--criteria ...]
        [--inspected-form ranges] [--max-records N] [--max-pages N]

It prints per rendition the status, parts, prompt characters and inline images, and totals of model
calls (one per part) and approximate prompt tokens (2.66 characters per token, measured).
Stage a bulk run: `qualify` and `rereview` take `--receipt D123` / `--receipts-file FILE` to review
only named documents (others without a saved review stay `pending-review`, `not-in-receipts`, at no
cost) and `--max-parts N` to defer documents needing more than N calls (`parts-deferred`). Keep
low-value classes out before review with exclusion rules: `"numbered_suffixes": true` matches rotated
and dated copies (`app.015185`, `report.2023-04-11`), alongside `.log`, `**/*.log.*` and `.svn-base`
(see `config/intake-exclusions.example.json`). A rendition that was `too-large` or `over-budget`
has no staged review, so re-run `cohort qualify` on its inbox to review it in parts (requests already
staged cost nothing). `cohort rereview` selects reviews held as
`standing-exception-budget-exceeded` (reason `budget-exceeded`) once the rendition needs parts, and
its dry run counts each part as a call. To make a re-reviewed document a regression guard, add an
authored case to the instance's ignored `config/evals.local.json`
(see [retrieval-evals](retrieval-evals.md)): query a phrase from the document's text, `expect_paths`
its rendition, `expect_confidence` `low` when it had inline images.

`python -m tools.intake.model_review evaluate --root ROOT --models-config FILE
--model M ... --rendition PATH ... [--controls] [--criteria standing-review-v1|-v2]
[--policy PATH] [--per-rendition] [--concurrency N] [--max-output-tokens N]` scores
candidate models on a sample (complete inspections, failed replies, decisions, token usage,
time, and whether a synthetic garbled/injection control was rejected) and prints a
body-free report with the selected model and rule. The report names the `criteria` it scored
under. `--criteria` picks the review prompt; by default it is the criteria of the standing
policy named by `--policy` (a file below ROOT, loaded like `qualify` does), else the newest
(`standing-review-v2`); `standing-review-v1` stays selectable to compare prompts. Score a model
under the criteria its instance's policy pins, or the numbers do not predict `qualify`.
`--per-rendition` adds `renditions`: one entry per `--rendition`, in argument order, with
`index`, `receipt_id`, `rendition_sha256` and, per model, `decision` (null when no valid
reply), `status`, `complete` and `usage`; it carries no titles, file names, text or
explanations, so a caller can join the receipt ids to its own strata and compute agreement.
Without it the output keeps the aggregate shape. `--concurrency N` (default 1, serial) runs
model calls on a bounded pool through the adaptive limiter that `qualify` uses: HTTP 429/503
halve the limit (see `throughput` in the report) on top of the transport's own retries, and
results are folded in argument order, so the report is the same as a serial run's apart from
timing. `--max-output-tokens N` sends `max_tokens` with each request (`usai_transport(...,
max_tokens=N)`); unset, the request is unchanged. Raise it when replies end at exactly the
default completion limit: truncated JSON is counted as `invalid-reply`. `estimate()` extrapolates
sample token usage to the admitted count and bytes. Record the chosen model,
rationale and estimate privately before any bulk review (and a budget ceiling, if
the owner sets one), and actual usage after it.

**Per-document state (`docs`).** The ledger keeps a derived row per cohort document, written in the
same transaction as the stage updates that change it. Requests stay authoritative; the table can be
dropped and rebuilt. For an existing ledger:

    python -m tools.intake.cohort backfill-docs --root ROOT           # dry run: rows that would be added
    python -m tools.intake.cohort backfill-docs --root ROOT --apply   # create the table, add missing rows
    python -m tools.intake.cohort audit-docs --root ROOT              # recompute from requests; report differences
    python -m tools.intake.cohort docs-status --root ROOT             # documents per state, one indexed query

Omissions (Kata e3ja): `ingest` and `qualify` also write one body-free `omissions` row per path they
leave out of the selection (refusals, rule exclusions, failed or unprocessed files, review outcomes
other than qualified), and `deselect --apply` one per removed selection. The MCP `omission` tool and
`python -m tools.context_index.cli omission --path P | --receipt D1` read them (`unknown` is not
`not-indexed`). The table needs no backfill: the next ledger writer creates it, and the next ingest run fills it.

    python -m tools.intake.cohort omissions-status --root ROOT                          # rows per disposition
    python -m tools.intake.cohort audit-omissions --root ROOT --inbox INBOX --system S  # refusal/exclusion rows vs a fresh classify

`audit-docs` reports body-free `missing`, `extra` and `differing` row counts (and each path under
`differences`) and never writes; a nonzero count means rebuild (drop `docs`, `backfill-docs --apply`)
or investigate. `ingest` and `qualify` never create the table by themselves. By default every
replay still reads and hashes every file. `ingest --trust-stat` skips the read and hash of an
extracted file whose stat identity equals its row (the first replay after a backfill fills the
identities), so use it only where no tool resets `ctime`; any other change is caught either way.

**Recovering a registration blocked as `changed-extraction-identity`.** The extractor's identity
is a hash of its code (`tools/extraction/extract.py`, plus `mhtml.py` for MIME HTML, and the
instance policy) and is pinned in the stage's saved intent when the stage first prepares. A
toolkit upgrade that edits those files, between a stage's first attempt and its replay, makes
`prepare != intent`: the stage blocks as `changed-extraction-identity`, and `replay` and
`recover-conflicts` cannot clear it because replay keeps the saved pin (an example is a
registration that lost a writer race recorded as `native-input` before concurrent writers were retried, replayed by
`recover-conflicts` after the upgrade). Do not edit the ledger or stage corrections by hand. Run

    python -m tools.intake.cohort recover-identity --root ROOT           # dry run
    python -m tools.intake.cohort recover-identity --root ROOT --apply

The dry run prints body-free counts: `candidates` (chains whose head is a blocked `extract-register`
whose last attempt was `changed-extraction-identity`) and `skipped`: `prepare-mismatch` (the paired
`extract-` request is missing or does not match the receipt and format), `prepare-blocked`, or
`source-unavailable` (the source no longer prepares, for example a changed or removed original).
`--apply` stages a correction request `<root>-c<n>` of the paired `extract-prepare` (when its head
prepared under a different extractor) and of the registration (with a fresh catalog pin), and settles
both. A correction goes through the store's validation like any request, so the identity check, the
source-hash check, catalog pinning and `rebase` apply to it unchanged, and a source or extractor that
moves again blocks it again. The next `ingest` or `qualify` follows the chain to the corrected
registration and reports the entry `extracted` with no new extraction work; it is then reviewed and
selected like any other rendition. Repaired chains are not candidates again. Run it while no ingest is
writing, as with `recover-conflicts`.

**Recovering extractions blocked by a since-fixed toolkit.** A PDF/image (or other) extraction that
a toolkit defect blocked, for example `extract-mutation` when the conversion child's file-size limit
refused the private model-asset copy, keeps its pinned extractor identity, so after the fix a `replay`
can only block again. Run

    python -m tools.intake.cohort recover-blocked-extractions --root ROOT --code CODE           # dry run
    python -m tools.intake.cohort recover-blocked-extractions --root ROOT --code CODE --apply

The dry run counts `candidates`: chain heads that are a blocked `extract-prepare` whose last attempt
failed with `CODE`. `--apply` stages a correction `<root>-c<n>` repeating each one's operation and
arguments and runs nothing (a multi-stage request is counted in `skipped`); the next `ingest` (or `qualify`) follows `correction_of` to it, converts it
with the other open extractions (`--extract-concurrency`), registers it, and it is then reviewed and
selected like any other rendition. A source or toolkit that still fails blocks the correction again.
Repaired chains are not candidates again. Run it while no ingest is writing.

**Recovering reviews blocked as `unresolved-evidence`.** Before accepted reviews with reported
contradictions or missing evidence qualified, they ended `standing-pending-review-unresolved-evidence`.
Run

    python -m tools.intake.cohort recover-unresolved-evidence --root ROOT           # dry run
    python -m tools.intake.cohort recover-unresolved-evidence --root ROOT --apply
    python -m tools.intake.cohort publish --root ROOT --policy POLICY --manifest MANIFEST

The dry run counts `candidates` (chain heads blocked that way whose saved, hash-verified findings
now evaluate as `qualified`) and `skipped.not-qualified` (blocked that way but still failing another
gate, for example a conflicting review). `--apply` makes no model call: it stages a correction
`<id>-c<n>` of each candidate with the same arguments, records the review and selects the rendition
under the shared manifest's capacity (`results.selection-capacity` leaves the select staged for a
later `qualify`). Qualified, rejected, deferred, exception and other pending reviews are not touched,
and a rerun finds nothing further. `publish` then makes the selections retrievable. Run it while no
`qualify` is writing.

Model calls made by `qualify` and `model_review evaluate` are recorded body-free (model and token
counts only, never prompts, documents or replies) as one session file per run in
`$AGENTSVIEW_DIRECT_API_DIR`, default `~/.agentsview/direct-api`, for AgentsView's Direct API agent.
A failure to write them never affects the run; it prints one stderr line naming only the exception type.
