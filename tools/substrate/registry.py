"""Named backends per port. Callers ask for a port by name instead of importing a backend module.

Every factory has the shape ``registry.<port>(name, *, root=...)``."""
from pathlib import Path

from tools.substrate.errors import BACKEND_CONFIG, DocumentStoreFailure
from tools.substrate.ports import Backup, DocumentStore, Extractor, FileIntake, Retriever


def _local_backup(root=None, **options):
    from tools.substrate.local_backup import LocalBackup  # lazy: the local backend imports the stores
    return LocalBackup()


def _docbank_backup(root=None, *, url=None, api_key=None, api_key_file=None, vault_root=None, repo=None):
    """The split backend: the vault by the docbank backup API, the Librarian stores by the local backend. Settings
    come from the arguments or the instance's ignored ``config/docbank.local.json``, as for the document store."""
    from tools.substrate import docbank_client  # lazy: only a docbank deployment needs the client
    from tools.substrate.docbank_backup import DocbankBackup
    settings = docbank_client.load_config(root) if root is not None else {}
    client = docbank_client.connect(root, url=url, api_key=api_key, api_key_file=api_key_file,
                                    timeout=docbank_client.BACKUP_TIMEOUT)
    return DocbankBackup(client, root=root, repo=repo if repo is not None else settings.get("backup_repo"),
                         vault_root=vault_root if vault_root is not None
                         else settings.get("vault_root", docbank_client.DEFAULT_VAULT_ROOT))


def _local_extractor(root=None, settings=None):
    from tools.substrate.local_extractor import LocalExtractor  # lazy: the local backend imports the readers
    return LocalExtractor(root, settings)


def _local_retriever(**context):
    from tools.substrate.local_retriever import LocalRetriever  # lazy: the local backend imports the index
    return LocalRetriever(**context)


def _local_document_store(root=None, **options):
    from tools.substrate.local_document_store import LocalDocumentStore  # lazy: it imports intake and the catalog
    if root is None:
        raise ValueError("The local document store needs an instance root")
    return LocalDocumentStore(root)


def _docbank_document_store(root=None, *, url=None, api_key=None, api_key_file=None, vault_root=None):
    """The docbank backend. The daemon URL and key come from the arguments or the instance's ignored
    ``config/docbank.local.json`` (never the repository); the daemon must run with ``[intake] api_only = true`` (``GET /api/v1/restrictions``)."""
    from tools.substrate import docbank_client  # lazy: only a docbank deployment needs the client
    from tools.substrate.docbank_document_store import DocbankDocumentStore
    settings = docbank_client.load_config(root) if root is not None else {}
    # An explicit argument is never replaced by the instance file: an empty or invalid one is a configuration error.
    url = settings.get("url") if url is None else url
    key_file = settings.get("api_key_file") if api_key_file is None else api_key_file
    if key_file is not None and (not isinstance(key_file, str) or not key_file):
        raise DocumentStoreFailure(BACKEND_CONFIG, "The API key file path is empty or not a string")
    if api_key is None and key_file is not None:
        key_path = Path(key_file)
        api_key = docbank_client.read_key(key_path if key_path.is_absolute() or root is None else Path(root) / key_path)
    client = docbank_client.Client(url, api_key)
    return DocbankDocumentStore(client, root=root, vault_root=vault_root if vault_root is not None
                                else settings.get("vault_root", docbank_client.DEFAULT_VAULT_ROOT))


_BACKUPS = {"local": _local_backup, "docbank": _docbank_backup}
_DOCUMENT_STORES = {"local": _local_document_store, "docbank": _docbank_document_store}
_EXTRACTORS = {"local": _local_extractor}
_RETRIEVERS = {"local": _local_retriever}
BACKENDS = {"backup": frozenset(_BACKUPS), "document_store": frozenset(_DOCUMENT_STORES),
            "extractor": frozenset(_EXTRACTORS), "retriever": frozenset(_RETRIEVERS)}


def backup(name="local", *, root=None, **options) -> Backup:
    """The backup backend ``name``. ``local`` needs nothing; ``docbank`` takes the instance ``root`` (its settings
    and identity map) and ``options`` (``url``, ``api_key``, ``api_key_file``, ``vault_root``, ``repo``)."""
    try:
        factory = _BACKUPS[name]
    except KeyError:
        raise ValueError(f"Unknown backup backend: {name}") from None
    return factory(root, **options)


def extractor(name="local", *, root=None, settings=None) -> Extractor:
    """The extractor backend ``name``. ``root`` is the instance root (its policy and runtime); ``settings``
    are policy settings the caller already loaded, so a backend does not read them again."""
    try:
        factory = _EXTRACTORS[name]
    except KeyError:
        raise ValueError(f"Unknown extractor backend: {name}") from None
    return factory(root, settings)


def document_store(name="local", *, root=None, **options) -> DocumentStore:
    """The document store backend ``name``. ``root`` is the instance root (the local backend needs it; docbank
    reads its settings and binds identity-map rows there); ``options`` are backend settings (docbank: ``url``,
    ``api_key``, ``api_key_file``, ``vault_root``)."""
    try:
        factory = _DOCUMENT_STORES[name]
    except KeyError:
        raise ValueError(f"Unknown document store backend: {name}") from None
    return factory(root, **options)


def file_intake(root) -> FileIntake:
    """The local file intake (``submit_file``, ``stage_files``): catalog receipts for files and drops. It is
    the local backend by design; a document bank does not declare it (see ``ports.FileIntake``)."""
    return _local_document_store(root)


def retriever(name="local", **context) -> Retriever:
    """A retriever bound to what its backend needs (the local one takes ``connection``, ``root`` and, for
    ``get``, the selection ``config``)."""
    try:
        factory = _RETRIEVERS[name]
    except KeyError:
        raise ValueError(f"Unknown retriever backend: {name}") from None
    return factory(**context)
