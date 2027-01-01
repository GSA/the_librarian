# Local-only substrate

Every substrate port (`Backup`, `DocumentStore`, `Extractor`, `Retriever`) has one backend, `local`. The docbank
backends, client, snapshot fence and routing were removed (Kata 5rx3) after the decision not to adopt Docbank.

- **A leftover backend choice is refused, never followed.** `config/substrate.local.json` may hold only
  `{"backend": "local"}` or be absent. A file that names `docbank` (with or without `local_capabilities`) makes
  `registry.settings` raise `BackendChoiceError` (a `ValueError` with code `docbank-no-longer-supported`), so search,
  backup and the integrity audit stop with a message that says to delete the file; nothing silently runs on another
  backend. Any other content is refused with `backend-choice-invalid`.
  Evidence: `tests/test_substrate_backend_choice.py`.
- **Old backups with a vault section do not verify.** A `librarian-instance-backup/2` backup (one whose header,
  manifest or sidecar names a `vault`) fails `instance_backup.verify` with `vault-backup-no-longer-supported`
  instead of reporting success with the vault unchecked. Backups without a vault section verify as before, including
  those whose catalog holds `substrate_identity_map` rows (the table itself is kept; see Kata ppq6).
  Evidence: `tests/test_instance_backup.py`.
- **Integrity audit.** `integrity audit` has no `--backend` option; it audits the local files.
