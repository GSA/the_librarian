# Docbank backup split (Kata r40f)

Descriptive: change code and tests first, then this file. With the `docbank` document-store backend the originals
live in the docbank vault, so a deployment backs up in two parts that a restore needs **together**. The default is
unchanged: `registry.backup("local")`, `python -m tools.instance_backup` and `python -m tools.backups` still archive
everything locally, with the same manifest (`librarian-instance-backup/1`).

## What each part holds

- **Vault, by docbank.** `registry.backup("docbank", root=..., repo=...)` initializes the daemon-host backup
  repository if needed (`POST /api/v1/backup/init`), captures a snapshot (`/snapshots`) and reads back every content
  byte (`/verify`) before anything else is written. The repository path is the argument `repo` or `backup_repo` in the
  ignored `config/docbank.local.json` (a daemon-host directory outside `$DOCBANK_HOME`; the daemon's own `[backup] repo`
  is the default). The daemon, URL and key settings are those of the document store ([its doc](docbank-document-store.md)).
- **Librarian stores, locally.** The local instance backup of the catalog (with its `substrate_identity_map`), review
  events, the other authority stores, the intake ledger, `config/*.local.json`, `.local/instance.json` and the
  selection manifest. An original is **not** archived only when all of these hold: it is bound to docbank, bound
  before the vault snapshot began, its catalog pin is usable, and its live docbank version has exactly the pinned hash
  (checked by metadata, no blob read). Every other file (renditions, sidecars, an original bound later or never,
  expanded archive members) is copied as before, so a failed or racing check keeps the local copy.

The archive is schema `librarian-instance-backup/2` only when a vault part exists. Its header and manifest carry
`vault` (`backend`, `repo_id`, `snapshot_id`, file count and bytes; the header also names each left-out original by
path, hash, size, artifact and docbank version, the manifest does not), `excluded.vault_files` / `vault_bytes` and
`readiness.vault_required: true`. The manifest names no document. `create` reports `vault_report` (the snapshot summary
and the read-back result).

## Verify

`verify` checks the archive offline as before, and additionally that every left-out original is pinned by the archived
catalog snapshot with the same path, hash and size and is bound there to the named docbank version, and that no left-out
path is also archived. The docbank backend then confirms the snapshot is in the configured repository (same repository
id) and re-reads it in full. `searchable_restore_ready` counts a left-out original as present, so it is true only for
the pair; `readiness.vault_required` says so.

## Restore order

1. **docbank.** `DocbankBackup.restore_vault(prefix, target)` restores the named snapshot into a new directory
   (`POST /api/v1/backup/restore`, loopback clients only, content, SQLite integrity and statistics proven). Serve it with
   an API-only configuration (backups exclude `config.toml`) and set `config/docbank.local.json` to it.
2. **Librarian stores.** Extract the tarball into the toolkit copy, `python -m tools.context_index.context_index build`, then
   `python -m tools.initialize --relocate`, then `python -m tools.store_audit`.
3. **Integrity.** `python -m tools.context_index.integrity --root . audit --backend docbank` hashes every local pinned
   file and every blob docbank holds for a bound original against the catalog pin; an original absent locally is left to
   the bank's check, so a vault that does not hold it is reported `missing`, never clean.

Handles are unchanged by a restore of the same snapshot; if the vault is re-seeded instead, `rebind_candidates` and
`identity_map.rebind` recover them.

## Not covered

Retention of the vault repository is docbank's (`backup forget`, `backup prune`, the schedule's `keep_last`);
`DocbankBackup.prune` only prunes the Librarian stores and never forgets a vault snapshot. The two parts are taken one
after another, not as one instant. The repository is not encrypted and is not offsite; copy it as docbank documents.

## Evidence

`tests/test_substrate_docbank_backup.py`: the Backup contract against a scratch daemon, the split and its
refusals, and `RestoreDrillTests` (the drill below). `tests/docbank_backup_eval.py` is the before/after eval; its
`drill` backs up both parts, wipes both, restores both and checks every identity-map row: bound blob hash equals the
catalog pin and the restored vault's bytes, a verified read, and a clean audit. Before and after numbers are in the pull
request.
