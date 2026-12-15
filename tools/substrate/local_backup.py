"""The ``local`` Backup backend: the existing store snapshots and portable instance archive, unchanged.

It wraps ``tools.backups`` (per-store inventory and retention, called through each store's own verifier) and
``tools.instance_backup`` (create, verify, inspect). Both keep their command lines; they now reach this class.
"""
from pathlib import Path

from tools import backups, instance_backup
from tools.substrate.errors import BackupFailure

OPTIONAL = ("claim-corrections", "agent-learnings", "agent-contradictions", "document-validity", "answer-cards")  # an instance that never initialized them has none


def _modules():
    from tools.catalog import catalog_store
    from tools.review_events import cards, contradictions, corrections, event_store, learnings, validity
    return {"catalog": catalog_store, "review-events": event_store, "claim-corrections": corrections,
            "agent-learnings": learnings, "agent-contradictions": contradictions, "document-validity": validity,
            "answer-cards": cards}


def _initialized(root):
    modules = _modules()
    return {name: module for name, module in modules.items()
            if name not in OPTIONAL or module.locations(root)[1].exists()}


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
    modules = _modules()
    if store not in modules:
        raise BackupFailure("unknown-store", f"Unknown store: {store}")
    return {store: modules[store]}
