"""Named backends per port. Callers ask for a port by name instead of importing a backend module."""
from tools.substrate.ports import Backup, Extractor


def _local_backup():
    from tools.substrate.local_backup import LocalBackup  # lazy: the local backend imports the stores
    return LocalBackup()


def _local_extractor(root=None, settings=None):
    from tools.substrate.local_extractor import LocalExtractor  # lazy: the local backend imports the readers
    return LocalExtractor(root, settings)


_BACKUPS = {"local": _local_backup}
_EXTRACTORS = {"local": _local_extractor}
BACKENDS = {"backup": frozenset(_BACKUPS), "extractor": frozenset(_EXTRACTORS)}


def backup(name="local") -> Backup:
    try:
        factory = _BACKUPS[name]
    except KeyError:
        raise ValueError(f"Unknown backup backend: {name}") from None
    return factory()


def extractor(name="local", *, root=None, settings=None) -> Extractor:
    """The extractor backend ``name``. ``root`` is the instance root (its policy and runtime); ``settings``
    are policy settings the caller already loaded, so a backend does not read them again."""
    try:
        factory = _EXTRACTORS[name]
    except KeyError:
        raise ValueError(f"Unknown extractor backend: {name}") from None
    return factory(root, settings)
