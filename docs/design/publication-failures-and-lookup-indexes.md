# Fast index publication and visible publication failures (Kata wpv2)

Audience: maintainers and operators. Descriptive; tests named below back each claim.

## Lookup indexes

`sections.path`, `sections.parent_id` and `aliases.section_id` are indexed (`sections_path`, `sections_parent`,
`aliases_section`), so removing a document and SQLite's foreign-key check for the children of each deleted section
use indexes, not table scans (`LookupIndexTests.test_deleting_a_document_searches_by_index_including_the_foreign_key_children`).

`tools/context_index/lookup_indexes.py` creates them, not the `DDL` in `context_index.py`: that file is part of
`engine_fingerprint`, and editing it makes every published index stale and forces a clean rebuild. `publish()` (used by
`context_index build` and the `index-build` stage) adds any missing index to the published index before an in-place
update, and to the index a clean build just wrote. An index built before this change gets them without a rebuild; one
that has them is not touched; indexes change no row or metadata (`test_an_index_built_before_the_indexes_gets_them_and_publishes_in_place`).
A reader that keeps its snapshot past `WAIT` only delays the indexes to the next publication; a fresh index that lacks them gets them when its `index-build` stage runs (nothing else changes). A database that is not a Librarian index of the supported schema is never touched. Measurements stay in the Kata and PR.

## Why a publication failed

The index's own refusals are turned into a code by `publish_failure.classify` (`publish-manifest-changed`,
`publish-inputs-changed`, `publish-locked`, `publish-files-differ`, `publish-count-mismatch`, `publish-integrity`,
`publish-index-unusable`; any other refusal of a selected file or selection is `publish-input-invalid`) and recorded as the
attempt's code instead of the catch-all `native-input`. The message, which can name a path, is never stored.

## A failure does not look like success

`cohort publish` and `cohort qualify` print `publication` (`status`, `available`, and `code` when it did not succeed;
for `qualify` under `counts.publication`) and exit 1 when the publication did not reach readers (`--no-publish` excepted).
Readers keep the previous index, as before.

## A later pass retries

A publication blocked for a transient reason (`TRANSIENT`: the manifest, sources or toolkit moved during the run, `native-input` of older records too). A lock held by another build keeps its existing retryable `native-busy` code and the stage's attempt limit (3), then needs an explicit `replay` (the report shows `dead-letter` and `qualify` exits 1) is staged again as the next revision of its request on the next
`publish` or `qualify`, at most `MAX_REVISIONS` (5) revisions. A real input error (`publish-files-differ`,
`publish-input-invalid`, `publish-integrity`, ...) stops at once and is not retried. A retryable failure keeps the stage's own
attempt limit (3).

## Toolkit changed during a publication

A failing run on a large instance coincided with a fast-forward of the toolkit checkout. `proof_cache` keys its
verification and freshness memos on all toolkit source, so a changed checkout changes `engine_fingerprint` inputs and the
memo key mid-run; the exact cause was not shown. A publication now records a digest of the toolkit's code files when it
starts and compares it before it commits, in the guard of the build, and before its final freshness check. A change fails the
stage as `toolkit-changed` (transient, so the next pass retries it on the new code) before the commit, which leaves the old
index published (`test_a_toolkit_update_during_publication_fails_it_early_and_a_later_pass_recovers`). The cheap input checks
(`prepare(...) == intent`, which re-reads the manifest and sources) already ran before the long work and at the commit.
Python modules already imported by the running process stay the old code; the retry runs the new one.
