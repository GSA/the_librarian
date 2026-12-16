# Shared review-store base (Kata kth2)

Part of the authority stores described in [identity-and-stores.md](current-state/identity-and-stores.md).

- **One base for the identical tier.** `tools/review_events/sqlite_store.py` holds `SqliteStore`, the storage code
  the claim-correction, agent-learning and agent-contradiction stores had copied three times: `locations`,
  `schema_sql`, `initialize`, `snapshot`, `verified_snapshot`, `backup`, `backup_inventory`, `prune` and
  `restore`, plus the shared `registered` (catalog receipt check) and `exact` (exact-field check) helpers.
- **What stays per store.** Each of `corrections.py`, `learnings.py` and `contradictions.py` keeps its contract,
  DDL, `contract_hash`, `inspect` (both hash chains and every record), `replay`, `append` and command line. It
  builds one `STORE = SqliteStore(...)` from them and binds the same module-level names
  (`corrections.backup`, `learnings.restore`, ...) to the object's methods, so callers and tests are unchanged.
  The hash-chain tier is not shared yet.
- **No format change.** Application ids, schema versions, DDL, store directories (`corrections/`, `learnings/`,
  `contradictions/` under the review-event home), database names, snapshot names and receipts
  (`backup_version` 1) are as before; refusal text names the store (`"<label> store is missing; run init first"`).
- **Evidence.** `tests/test_sqlite_store.py` pins each store's `schema_sql()` to the SHA-256 it had before the
  base, the module surface, directory and database names, and an init, backup, verify and restore round trip with
  the receipt field set. The existing `tests/test_corrections*.py`, `test_learnings.py`, `test_contradictions.py`,
  `test_store_durability.py`, `test_store_busy.py` and `test_instance_backup.py` cover the behavior itself.
