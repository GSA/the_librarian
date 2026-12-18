# Published snapshot reader

`tools/context_index/snapshot.py` owns opening, assessing, rechecking and stamping a published-index read
(Kata 52v7); it adds no store migration and no write behavior.

- `resolve(root, manifest, db)` is the one way a reader finds the manifest path, live config, manifest hash
  and index path (`cli`, `cards`, `corrections`, `silver`).
- `Reader.begin()` assesses the snapshot and refuses a whole-index reason; `recheck()` refuses a result
  assembled across a change in the whole-index inputs or in `published_at`, the pending set or the stale set;
  `stamp()` adds `index_published_at`, `pending_documents`, `pending_paths` and, when documents are stale,
  `stale_paths` (`State.listed()` is the same list `status` reports). `cli` document reads, `Selection`
  (`catalog --selected`, `review-events`, `omission`), `match-cards` and claim-correction recording all use it.
- A reader that keeps the index open for its queries (`cli` document reads, `cards`, `corrections`) checks
  against that connection, so one result is one file's snapshot. `Selection` holds no connection and reopens
  the index for each check, so a publication swapped in during the read is a changed snapshot and refuses.
  Both predate this change; neither serves a mix.
- `renditions._in_boundary` is the single version-boundary predicate (original artifact, canonical original of
  its receipt, not excluded, same audience, original path allowed) that `selected_successors` applies at every
  hop of its walk and `_superseded` applies to every ancestor, so audience, exclusion and policy limits cannot
  drift apart.

Silver reads (`context`, `work-items`, `graph`, `query`) keep `silver.open_projection` and `Currency`: they
judge each projected row against the index and overlays rather than classify the index's documents, so their
contract does not match `assess` (a new document is pending, a changed row is withheld or flagged). They share
`resolve` only. Their continuation tokens pin the rows shown, so an overlay edit that touches none of them
leaves a cursor valid and one that touches a shown row refuses the next page.

Tests: `tests/test_snapshot_reader.py` (and `tests/test_published_snapshot.py`, `tests/test_silver_queries.py`).
