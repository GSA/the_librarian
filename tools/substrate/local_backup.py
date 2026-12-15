"""The ``local`` Backup backend: the existing store snapshots and portable instance archive, unchanged.

It wraps ``tools.backups`` (per-store inventory and retention, called through each store's own verifier) and
``tools.instance_backup`` (create, verify, inspect). Both keep their command lines; they now reach this class.
"""
from pathlib import Path

from tools import backups, instance_backup, stores
from tools.substrate.errors import BackupFailure



def _initialized(root):  # an optional store the instance never initialized has none
    return {store.name: store.load() for store in stores.AUTHORITY if not store.optional or store.exists(root)}


class LocalBackup:
    name = "local"

    def create(self, root, output, *, exclude_archive_members=False):
        return self._wrapped(instance_backup.create, root, output,
                             exclude_archive_members=exclude_archive_members)

    def verify(self, prefix, *, workdir=None):
        return self._wrapped(instance_backup.verify, prefix, workdir=workdir)

    def inspect(self, prefix):
        return self._wrapped(instance_backup.inspect, prefix)

    def inventory(self, root):
        return {name: module.backup_inventory(Path(root)) for name, module in _initialized(root).items()}

    def prune(self, root, *, store="all", apply=False):
        stores = _initialized(root) if store == "all" else _chosen(store)
        try:
            return {name: module.prune(Path(root), apply=apply) for name, module in stores.items()}
        except backups.BackupError as error:  # a store's retention setting is invalid
            raise BackupFailure("backup-refused", str(error)) from error

    @staticmethod
    def _wrapped(call, *args, **kwargs):
        """Instance-archive refusals keep their short code; every other error propagates as before."""
        try:
            return call(*args, **kwargs)
        except instance_backup.InstanceBackupError as error:
            raise BackupFailure(error.code) from error


def _chosen(store):  # a single named store
    chosen = {s.name: s for s in stores.AUTHORITY}.get(store)
    if chosen is None:
        raise BackupFailure("unknown-store", f"Unknown store: {store}")
    return {store: chosen.load()}
