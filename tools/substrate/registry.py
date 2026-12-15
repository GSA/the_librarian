"""Named backends per port. Callers ask for a port by name instead of importing a backend module."""
from tools.substrate.ports import Backup, DocumentStore, Extractor


def _local_backup():
    from tools.substrate.local_backup import LocalBackup  # lazy: the local backend imports the stores
    return LocalBackup()


def _local_extractor(root=None, settings=None):
    from tools.substrate.local_extractor import LocalExtractor  # lazy: the local backend imports the readers
    return LocalExtractor(root, settings)


def _local_document_store(root):
    from tools.substrate.local_document_store import LocalDocumentStore  # lazy: it imports intake and the catalog
    return LocalDocumentStore(root)


_BACKUPS = {"local": _local_backup}
_DOCUMENT_STORES = {"local": _local_document_store}
_EXTRACTORS = {"local": _local_extractor}
BACKENDS = {"backup": frozenset(_BACKUPS), "document_store": frozenset(_DOCUMENT_STORES),
            "extractor": frozenset(_EXTRACTORS)}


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


def document_store(root, name="local") -> DocumentStore:
    try:
        factory = _DOCUMENT_STORES[name]
    except KeyError:
        raise ValueError(f"Unknown document store backend: {name}") from None
    return factory(root)
