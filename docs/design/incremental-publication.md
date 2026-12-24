# Incremental index publication (Kata e284)

A routine publication used to rebuild every row of the search index: with about 27.4k selected
renditions a two-file change cost minutes, almost all of it re-verifying and re-inserting documents that
had not changed (`small-update-publication.md`). `context_index.build` now updates the published index
**in place** when only some selected renditions changed, and keeps the clean build for everything else.
Original evidence, reviews, corrections and provenance are untouched; only the derived index is written.

## What counts as unchanged

A selected rendition is unchanged when all of these hold, and is then neither opened nor rewritten:

* its manifest entry equals the one the index was published from (`published_selection`);
* the catalog's pin for it (`renditions.pinned_identity`'s per-selection piece: receipt, original,
  rendition, relationship and submission sidecar, hashed) equals the pin the index recorded
  (`document_pins`), so a policy, audience, handling or confidence input that lives in the catalog counts
  as a change even when the text is identical;
* every review event it cites is still present and not superseded (a correction re-qualifies it);
* every retained file the publication read for it (extraction, original, sidecar) still has the device,
  inode, size, mtime and ctime recorded in `document_stamps` when the index was written. A write always
  moves ctime, which cannot be set, so this detects an in-place rewrite that restores the mtime. A file
  that was too new to trust when stamped (`proof_cache.RACY_NS`), or any path that cannot be stamped,
  leaves an empty record and is verified in full next time.

Everything else (added, edited, re-pinned, re-reviewed) gets the same full verification a clean build
gives (`renditions._check_selection`), including re-hashing the extraction, original and sidecar, so an
altered or unreadable file refuses exactly as before, with the same named-files message.

The identity of the whole selection (`rendition_identity`) is computed from the catalog pins and the
review state alone, so it equals the value a clean build computes. That is the one corpus-wide read left:
catalog pins for every selection, the supersession walk and the review-event replay (see Remaining cost).

## Transaction, readers and recovery

The update is one SQLite rollback-journal transaction (`BEGIN IMMEDIATE`, then `COMMIT`) on the published
file, taken under the existing publication lock after the same pre-publication checks the clean build runs
(manifest unchanged, maintained documents unchanged, engine and policy metadata, standing-policy guard, the
document count, resolvable contexts for the written documents). It replaces the changed documents' rows
(sections, aliases, locations, full-text entries, confidence, pins, stamps, rendition metadata), the
`superseded_receipts` differences, the stored selection and the metadata (`rendition_identity`,
`manifest_hash`, `published_at`) together.

* **A reader sees one generation.** `readonly()` now opens a snapshot (`BEGIN`) that lasts until the
  connection closes, so a reader answers wholly from the generation it opened. A reader that holds its
  snapshot makes the writer wait (`LOCK_WAIT`, 20 s); if the wait runs out the update reports
  `NotIncremental` and the clean build runs, which replaces the file as before (a held reader keeps the
  old file). It is never a mix.
* **Failure and interruption.** Any refusal before `COMMIT` rolls back and leaves the last good generation
  published. A process killed mid-transaction leaves a hot `-journal`. A publisher rolls it back itself on
  taking the publication lock (`roll_back_journal`); a reader does so only when no publisher holds the lock
  (`recover_journal`). Either restores the last generation exactly.
* **Retries.** The update is idempotent: the same inputs give the same index (or `unchanged`, which writes
  nothing, not even a transaction commit).
* **No stale or revoked content as current.** Deselected, superseded or re-reviewed documents are deleted
  in the same transaction that publishes their replacements, and readers' document-level staleness checks
  (`snapshot.py`) are unchanged.

## Clean build fallback (visible)

`build()` returns `publication = {mode, fallback, documents_written, documents_removed, documents_unchanged}`,
and the `index-build`/`standing-publish` stage evidence carries it. `mode` is `incremental`, `unchanged`
or `clean`; `fallback` names why a clean build ran:

| Reason | When |
| --- | --- |
| `no published index` | first publication, recovery, or a deleted index |
| `<key> changed` | engine, schema, policy, audience or corpus-root metadata changed |
| `maintained documents or context rules changed` | the Markdown documents or context rules differ |
| `document stamps missing` | the index was written before this change (one clean build migrates it) |
| `published index fragmented` | more than a quarter of the file's pages are free |
| `delta too large for an in-place update` | more than 2,000 changed documents, or more than half of the selection |
| `catalog pins contradict a selection`, `verified record differs from its catalog pin` | the full check then names the file |
| `in-place update unavailable: ...` | a reader or writer held the lock beyond `LOCK_WAIT` |
| `clean build requested` | `LIBRARIAN_FULL_BUILD=1` |

`LIBRARIAN_FULL_BUILD=1` is the escape hatch and the equality oracle: `tests/test_incremental_publication.py`
compares every row and the FTS ranking of an in-place update to a clean build of the same inputs after
adding, removing and reordering selections.

## Compatibility, migration and rollback

* A new table, `document_stamps(path, stamps)`, joins the index schema (snapshot `tools/schemas/context-index.sql`).
  An index without it is read as before; the first publication after upgrading is a clean build and
  creates it. `schema_version` is unchanged because readers do not use the table.
* A document's stored `qualification` no longer repeats the review store's global `state_token`: that token
  changes with every review anywhere, so keeping it per document would make every document differ after any
  review. It is bound by the index's `rendition_identity`. A reader of `get`/`get-many` metadata no longer sees `review_state` inside `qualification`.
* Rollback: revert the commit; an index with the extra table is still a valid index for the old code. Set
  `LIBRARIAN_FULL_BUILD=1` to stop using the in-place path without a revert.

## Remaining corpus-wide costs

Per publication, independent of the delta: loading the manifest and catalog pins for every selection (about
5 s at 27.4k), the full review-event replay (about 4 s once per process; it is now done once per process, not
three times, `event_history._REPLAYED`), the supersession walk (about 1 s), the standing-policy guard's
per-file audience (served from the catalog for trusted files, so no file is opened), and the clean-build
`integrity_check` which the in-place path skips (SQLite's own journal covers it; the document-count and
foreign-key constraints still apply). The full-text and section rows of unchanged documents are neither read nor written.

## Evidence

* Equality, no-op, fail-closed, interruption and reader tests: `tests/test_incremental_publication.py`.
* Benchmark: `tools/diagnostics/incremental_publish_benchmark.py` (0/1/100 changes; incremental vs clean vs
  a baseline checkout of main; warm/cold; samples; verified-document, extraction-open, bytes and
  fallback counts; a total deadline, a durable JSONL log and an exit status). Results are recorded in Kata e284 and the PR.
