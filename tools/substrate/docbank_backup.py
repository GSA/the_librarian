"""The ``docbank`` Backup backend: the vault by docbank's backup API, the Librarian's own stores locally (Kata r40f).

A deployment whose originals live in docbank backs up in two parts that a restore needs together:

* **Vault.** ``create`` initializes the repository if needed, captures a snapshot (``POST /api/v1/backup/snapshots``)
  and proves it (``POST /api/v1/backup/verify``, every content byte) before anything else is written.
* **Librarian stores.** The local instance backup (``tools.instance_backup``) of the catalog and its identity map,
  review events, the other authority stores, the intake ledger, the instance config and the selection manifest. It
  stops archiving an original the vault holds: only a bound original that was bound before the snapshot began, whose
  catalog pin is still usable and whose live docbank version has exactly the pinned hash is left out, and the backup
  names it (path, hash, size, artifact and bank version) so ``verify`` can check each one against the archived
  catalog. Everything else (renditions, sidecars, an original bound later or never, expanded archive members) is
  copied as before.

``verify`` checks the archive offline and then re-verifies the named snapshot. ``restore_vault`` restores that
snapshot with the daemon's restore API; the runbook order is: restore docbank, restore the Librarian stores
(extract, ``initialize --relocate``), then run the identity-map integrity audit. The daemon host holds the repository,
so a backup, restore or explicit repository path is accepted only from a loopback client.
"""
import json

from tools import instance_backup
from tools.catalog.contracts import now
from tools.substrate import docbank_client, identity_map
from tools.substrate.errors import BackupFailure, DocumentStoreFailure
from tools.substrate.local_backup import LocalBackup

VAULT_TAG = "librarian-instance-backup"
JSON = {"Content-Type": "application/json"}


class DocbankBackup:
    name = "docbank"

    def __init__(self, client, *, root=None, repo=None, vault_root=docbank_client.DEFAULT_VAULT_ROOT):
        self.client, self.root, self.repo, self.vault_root = client, root, repo, vault_root
        self.local = LocalBackup()

    # -- the vault part --------------------------------------------------------------------------------

    def _call(self, method, path, body=None, *, expect=(200,), query=None):
        try:
            return self.client.call(method, path, expect=expect, query=query,
                                    headers=JSON if body is not None else None,
                                    body=None if body is None else json.dumps(body).encode()).json()
        except DocumentStoreFailure as error:  # a transport or HTTP refusal: the code and status only
            raise BackupFailure("vault-" + error.code, str(error)) from error

    def _repo(self, **extra):
        return {**({"repo": self.repo} if self.repo else {}), **extra}

    def ensure_repository(self):
        """Initialize the vault's backup repository when it is not one yet (an initialized one is left alone)."""
        try:
            response = self.client.send("POST", "/api/v1/backup/init", headers=JSON,
                                        body=json.dumps(self._repo()).encode())
        except DocumentStoreFailure as error:  # docbank is not reachable
            raise BackupFailure("vault-" + error.code, str(error)) from error
        if response.status not in (200, 409):  # 409: already initialized
            raise BackupFailure("vault-" + docbank_client.refusal(response).code, "docbank refused to initialize the repository")

    def snapshots(self):
        """``(repository id, [snapshot summary])`` of the vault's backup repository."""
        found = self._call("GET", "/api/v1/backup/snapshots", query=self._repo())
        return found["repository"]["id"], found["items"]

    def snapshot(self):
        return self._call("POST", "/api/v1/backup/snapshots", {**self._repo(), "tag": VAULT_TAG})

    def verify_snapshot(self, snapshot_id):
        """Read back every content byte of ``snapshot_id``; ``BackupFailure`` unless there is no problem."""
        report = self._call("POST", "/api/v1/backup/verify", {**self._repo(), "snapshot_id": snapshot_id})
        if report["problems"] or report["snapshots"] != [snapshot_id]:
            raise BackupFailure("vault-verify-failed", f"{len(report['problems'])} problem(s) in the vault snapshot")
        return {"blobs_checked": report["blobs_checked"], "bytes_read": report["bytes_read"], "problems": 0}

    def restore_vault(self, prefix, target, *, overwrite=False):
        """Restore the vault snapshot a backup names into the new directory ``target`` (daemon-host path, loopback
        only), proving content, SQLite integrity and statistics. The caller then starts a daemon on ``target``."""
        vault = self.local.inspect(prefix).get("vault")
        if vault is None:
            raise BackupFailure("no-vault-part", "This backup has no vault part")
        report = self._call("POST", "/api/v1/backup/restore", {
            **self._repo(), "snapshot_id": vault["snapshot_id"], "target": str(target), "overwrite": bool(overwrite)})
        proof = report["proof"]
        if not all(proof.values()):
            raise BackupFailure("vault-restore-unproven", "docbank did not prove the restored vault")
        return {"snapshot_id": report["snapshot_id"], "document_blobs": report["document_blobs"],
                "document_bytes": report["document_bytes"], "proof": proof,
                "duration_seconds": report["duration_seconds"]}

    # -- the Backup port -------------------------------------------------------------------------------

    def create(self, root, output, *, exclude_archive_members=False):
        root, _ = self.local._wrapped(instance_backup.check_output, root, output)  # refuse before the vault is touched
        store = self._store(root)
        self.ensure_repository()
        started = now()
        taken = self.snapshot()
        verified = self.verify_snapshot(taken["id"])
        repository, listed = self.snapshots()
        if taken["id"] not in {item["id"] for item in listed}:
            raise BackupFailure("vault-snapshot-missing", "The new vault snapshot is not in the repository")
        try:
            files = identity_map.held_originals(root, store, bound_before=started)
        except DocumentStoreFailure as error:
            raise BackupFailure("vault-" + error.code, str(error)) from error
        vault = {"backend": self.name, "repo_id": repository, "snapshot_id": taken["id"], "files": files}
        manifest = self.local._wrapped(instance_backup.create, root, output,
                                       exclude_archive_members=exclude_archive_members, vault=vault)
        return {**manifest, "vault_report": {"snapshot": taken, "verified": verified}}

    def verify(self, prefix, *, workdir=None):
        result = self.local.verify(prefix, workdir=workdir)
        vault = result.get("vault")
        if vault is not None:
            repository, listed = self.snapshots()
            if repository != vault["repo_id"] or vault["snapshot_id"] not in {item["id"] for item in listed}:
                raise BackupFailure("vault-snapshot-missing", "The vault snapshot is not in the configured repository")
            result = {**result, "vault": {**vault, "verified": self.verify_snapshot(vault["snapshot_id"])}}
        return result

    def inspect(self, prefix):
        return self.local.inspect(prefix)

    def inventory(self, root):
        """The local stores' inventory plus the vault repository's snapshots under ``vault``."""
        _, listed = self.snapshots()
        return {**self.local.inventory(root),
                "vault": {"snapshots": len(listed), "total_bytes": sum(item["blob_bytes"] for item in listed),
                          "newest": max((item["created_at"] for item in listed), default=None)}}

    def prune(self, root, *, store="all", apply=False):
        """Retention of the Librarian stores. The vault repository's retention is docbank's own (``backup forget``,
        ``backup prune``, the schedule's ``keep_last``); this backend never forgets a vault snapshot."""
        return self.local.prune(root, store=store, apply=apply)

    def _store(self, root):
        from tools.substrate.docbank_document_store import DocbankDocumentStore  # the daemon must be api-only
        try:
            return DocbankDocumentStore(self.client, root=root, vault_root=self.vault_root)
        except DocumentStoreFailure as error:
            raise BackupFailure("vault-" + error.code, str(error)) from error
