"""Named backends per port. Callers ask for a port by name instead of importing a backend module."""
from tools.substrate.ports import Backup, Retriever


def _local_backup():
    from tools.substrate.local_backup import LocalBackup  # lazy: the local backend imports the stores
    return LocalBackup()


def _local_retriever(**context):
    from tools.substrate.local_retriever import LocalRetriever  # lazy: the local backend imports the index
    return LocalRetriever(**context)


_BACKUPS = {"local": _local_backup}
_RETRIEVERS = {"local": _local_retriever}
BACKENDS = {"backup": frozenset(_BACKUPS), "retriever": frozenset(_RETRIEVERS)}


def backup(name="local") -> Backup:
    try:
        factory = _BACKUPS[name]
    except KeyError:
        raise ValueError(f"Unknown backup backend: {name}") from None
    return factory()


def retriever(name="local", **context) -> Retriever:
    """A retriever bound to what its backend needs (the local one takes ``connection``, ``root`` and, for
    ``get``, the selection ``config``)."""
    try:
        factory = _RETRIEVERS[name]
    except KeyError:
        raise ValueError(f"Unknown retriever backend: {name}") from None
    return factory(**context)
