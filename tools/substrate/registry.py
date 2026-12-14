"""Named backends per port. Callers ask for a port by name instead of importing a backend module."""
from tools.substrate.ports import Backup


def _local_backup():
    from tools.substrate.local_backup import LocalBackup  # lazy: the local backend imports the stores
    return LocalBackup()


_BACKUPS = {"local": _local_backup}
BACKENDS = {"backup": frozenset(_BACKUPS)}


def backup(name="local") -> Backup:
    try:
        factory = _BACKUPS[name]
    except KeyError:
        raise ValueError(f"Unknown backup backend: {name}") from None
    return factory()
