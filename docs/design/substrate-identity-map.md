# Substrate identity map (Kata 0ga7)

How the Librarian binds its own identities to a document-store backend's handles. Descriptive: change code and
tests first, then this file.

## What it is

The catalog stays the only authority for receipt (`D<n>`), source (`S<n>`), artifact (`A-...`) and rendition
path identity, for the SHA-256 pins and for supersession. `catalog.sqlite3` also holds the table
`substrate_identity_map`, one row per bound artifact (an original, or a generated rendition) and backend
(`local` or `docbank`). A backend handle (`backend_document_id`, `backend_version_id`) is a storage attribute. No
locator, selection entry, review event or index row holds one, so a backend wipe and re-seed changes handles only.

Columns: `receipt_id`, `artifact_id`, `source_id`, `rendition_path`, `source_sha256`, `rendition_sha256`,
`collector_receipt_id`, `origin_key`, `backend_kind`, `backend_document_id`, `backend_version_id`,
`backend_blob_sha256`, `bound_at_revision`, `bound_at`. Unique indexes: `(backend_kind, backend_version_id)`,
`(receipt_id, backend_kind, artifact_id)` and `(rendition_path, backend_kind)` where the path is not null; lookup
indexes on `(source_sha256, origin_key)` and `collector_receipt_id`. A `CHECK` requires
`backend_blob_sha256 = COALESCE(rendition_sha256, source_sha256)`. Triggers make every key column immutable
(only the two handle columns and the bound-at columns change, by rebind) and refuse deletes. `repin` alone lifts
the key trigger, inside its own transaction, and restores it before commit.
Evidence: `tests/test_substrate_identity_map.py::StorageTests`.

## Where it lives in the catalog

The map sits beside the immutable revision history, not in it. Binding writes no revision and does not change the
state token (`BindTests::test_a_binding_never_changes_the_catalog_history_or_state_token`). It still takes the
writer lock, the verified daily snapshot, one atomic sealed commit and a read-validation receipt
(`catalog_store.commit_identity_map`), and it travels in catalog snapshots and restores
(`StorageTests::test_the_map_travels_in_a_catalog_backup_and_restore`). A new catalog is created with the map; an
older catalog gains it on the first bind and verifies unchanged until then (`absent`). A catalog with only part of
it is refused by full inspection, never repaired (`test_a_partial_or_altered_map_is_refused_not_repaired`).
Inspection checks the map's structure only. A binding whose catalog pin later changes (a re-pin) is not a
catalog defect: a read of it fails closed and the audit reports it until `repin` recovers it
(`StorageTests::test_a_repinned_artifact_makes_its_stale_binding_fail_closed_and_show_in_the_audit`). Selection scope: `pins.Snapshot.identity_rows` and
`identity_map.bindings` take `receipt_ids` and return only those receipts' rows.

## Join key and hash checks

The join key from Collector to backend to Librarian is `(source_sha256, origin_key)`, with `rendition_sha256`
separating renditions. `origin_key` is `collector:<upstream_key>` when the drop descriptor carries the Collector's
`upstream_key`, else `receipt:<Librarian receipt id>`; equal bytes from different upstream items stay distinct
(`BindTests::test_equal_bytes_from_different_upstream_items_have_different_join_keys`).
`collector_receipt_id` is stored when given. `tools/intake/upload.py` accepts the optional descriptor fields
`collector_receipt_id`, `upstream_key`, `origin.upstream_id` and `origin.instance` (`receipt_identity` reads
them). They are not part of a submission's identity: the sidecar and catalog pins are written from the v1 fields,
so re-staging an ingested submission with them is the same submission, not `submission_conflict`
(`tests/test_intake_upload.py::CollectorIdentityTests`).

`tools/substrate/identity_map.py`:

- `bind(root, store, artifact_id, version, ...)` refuses a handle whose blob hash is not the catalog pin
  (`IntegrityMismatch`, nothing written), a second handle for a bound artifact (`binding-refused`) and an
  artifact that is not a present, hashed original or rendition of a receipt (a rendition's original must be present too). Binding the same handle again returns
  the same row.
- `read_verified` and `get` re-check the backend's hash against the catalog pin on every read and fail closed
  (`ReadTests`).
- `audit` hashes every bound blob; `integrity.audit(root, stores=[store])` merges its mismatches into its report,
  so `integrity.audit --record` style recording flags the documents `integrity-changed`
  (`AuditTests`).

## Re-seed and rebind

`rebind(root, store, candidates)` takes what a re-seeded backend now holds, matches each candidate to the one
binding with the same `(source_sha256, origin_key, rendition_sha256)`, checks the blob hash against the pin and
updates only the two handle columns. Receipt, source, artifact and rendition identity, the state token, the
selection manifest and the context index are unchanged, and a version pin answers the same before and after
(`RebindTests`). Two candidates for one identity are refused with nothing written; unmatched candidates and
unbound artifacts are reported.

`repin(root, store, candidates)` recovers a binding after a catalog re-pin. Given the artifact and the handle now
holding its current pinned bytes, it moves the row's hashes and handles to the current pin, with no schema change (refused unless the
binding is stale and the blob hash is the pin, all or nothing) and leaves every Librarian identity and the catalog
history unchanged; reads and the audit are clean afterwards
(`StorageTests::test_a_stale_binding_is_recovered_by_repin_and_the_audit_is_clean`,
`test_repin_refuses_a_wrong_blob_a_fresh_binding_and_a_hand_edited_hash`).

## Supersession

`correction_of` supersession stays in the catalog (`version-of` relationships and the index's
`superseded_receipts`); binding a backend changes neither, and `10ee` pins compare the Librarian `source_sha256`
(`SupersessionTests`). `propagate_supersession` calls `DocumentStore.mark_superseded(old handle, new handle)` for
each catalog supersession between bound originals, on bind (either order) and after a rebind. It is idempotent.
After a partial re-seed, a pair whose handles the backend does not hold yet is listed in the rebind report's
`deferred_supersession` and propagated by the rebind that completes it.
