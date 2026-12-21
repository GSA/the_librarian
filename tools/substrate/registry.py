"""Named backends per port. Callers ask for a port by name instead of importing a backend module.

Every factory has the shape ``registry.<port>(name, *, root=...)``."""
import json
from pathlib import Path
import stat

from tools.substrate.errors import BACKEND_CONFIG, BackupFailure, DocumentStoreFailure, ExtractionFailure, RetrieverFailure, SubstrateFailure
from tools.substrate.ports import Backup, DocumentStore, Extractor, FileIntake, Retriever


def _local_backup(root=None, **options):
    from tools.substrate.local_backup import LocalBackup  # lazy: the local backend imports the stores
    return LocalBackup()


def _local_extractor(root=None, settings=None):
    from tools.substrate.local_extractor import LocalExtractor  # lazy: the local backend imports the readers
    return LocalExtractor(root, settings)


def local_extraction(root=None, settings=None):
    """The local extraction adapter: the ``local`` Extractor backend with the helpers only it has.

    ``payload`` (the engine's payload without a ``Rendition`` wrapper), ``lifecycle`` (the module that prepares and
    registers a format's rendition in the catalog) and ``reader_version`` (the request-name suffix) belong to
    intake's catalog lifecycle, which is local by design, so they are not on the ``Extractor`` port. Callers that
    need them ask for this adapter by name instead of for a port backend."""
    return _local_extractor(root, settings)


def _local_retriever(**context):
    from tools.substrate.local_retriever import LocalRetriever  # lazy: the local backend imports the index
    return LocalRetriever(**context)


def _docbank_retriever(*, connection, root, config=None, db=None, state=None, as_of=None, url=None, api_key=None,
                       api_key_file=None, profile=None, record=None):
    """The docbank Retriever: section search and exact reads fenced to the snapshot published with the index at
    ``db`` (``tools.substrate.docbank_snapshot``). Connection settings follow ``_docbank_document_store``; ``profile``
    (or ``retrieval_profile``, else ``extraction_profile``, in the instance file) names the processing profile."""
    from tools.substrate.docbank_retriever import DocbankRetriever
    client, settings = _docbank_client(root, url, api_key, api_key_file, RetrieverFailure)
    profile = profile if profile is not None else settings.get("retrieval_profile", settings.get("extraction_profile"))
    return DocbankRetriever(client, connection=connection, root=root, config=config, db=db, state=state,
                            profile=profile, as_of=as_of, record=record)


def _local_document_store(root=None, **options):
    from tools.substrate.local_document_store import LocalDocumentStore  # lazy: it imports intake and the catalog
    if root is None:
        raise ValueError("The local document store needs an instance root")
    return LocalDocumentStore(root)


def _docbank_client(root, url, api_key, api_key_file, failure):
    """``(client, instance settings)`` for a docbank daemon, from the arguments or the instance's ignored
    ``config/docbank.local.json``; ``failure`` is the port's failure type for a configuration refusal."""
    from tools.substrate import docbank_client  # lazy: only a docbank deployment needs the client
    try:
        return _docbank_connection(docbank_client, root, url, api_key, api_key_file, failure)
    except SubstrateFailure as error:
        if isinstance(error, failure):
            raise
        raise failure(error.code, str(error)) from error


def _docbank_connection(docbank_client, root, url, api_key, api_key_file, failure):
    settings = docbank_client.load_config(root) if root is not None else {}
    # An explicit argument is never replaced by the instance file: an empty or invalid one is a configuration error.
    url = settings.get("url") if url is None else url
    key_file = settings.get("api_key_file") if api_key_file is None else api_key_file
    if key_file is not None and (not isinstance(key_file, str) or not key_file):
        raise failure(BACKEND_CONFIG, "The API key file path is empty or not a string")
    if api_key is None and key_file is not None:
        key_path = Path(key_file)
        api_key = docbank_client.read_key(key_path if key_path.is_absolute() or root is None else Path(root) / key_path)
    return docbank_client.Client(url, api_key), settings


def _docbank_document_store(root=None, *, url=None, api_key=None, api_key_file=None, vault_root=None):
    """The docbank backend. The daemon URL and key come from the arguments or the instance's ignored
    ``config/docbank.local.json`` (never the repository); the daemon must run with ``[intake] api_only = true`` (``GET /api/v1/restrictions``)."""
    from tools.substrate import docbank_client
    from tools.substrate.docbank_document_store import DocbankDocumentStore
    client, settings = _docbank_client(root, url, api_key, api_key_file, DocumentStoreFailure)
    return DocbankDocumentStore(client, root=root, vault_root=vault_root if vault_root is not None
                                else settings.get("vault_root", docbank_client.DEFAULT_VAULT_ROOT))


def _docbank_extractor(root=None, settings=None, *, url=None, api_key=None, api_key_file=None, profile=None,
                       layout=None):
    """The docbank Extractor backend: renditions of versions the docbank document store retains. Connection
    settings follow ``_docbank_document_store``; ``profile`` (or ``extraction_profile`` in the instance file) names the
    daemon's processing profile (required: the daemon lists them at ``GET /api/v1/processing/profiles``). ``layout`` (or ``extraction_layout`` in the instance file)
    is ``docbank`` (default) or ``local``: with ``local``, PDF and image extraction stay with the local Docling worker."""
    from tools.substrate.docbank_extractor import DocbankExtractor
    client, found = _docbank_client(root, url, api_key, api_key_file, ExtractionFailure)
    layout = layout if layout is not None else found.get("extraction_layout", "docbank")
    if layout not in ("docbank", "local"):
        raise ExtractionFailure(BACKEND_CONFIG, "The extraction layout is docbank or local")
    return DocbankExtractor(client, root=root, local=_local_extractor(root, settings) if layout == "local" else None,
                            profile=profile if profile is not None else found.get("extraction_profile"))


def _docbank_backup(root=None, *, url=None, api_key=None, api_key_file=None, vault_root=None, repo=None):
    """The split backend: the vault by the docbank backup API, the Librarian stores by the local backend. Settings
    come from the arguments or the instance's ignored ``config/docbank.local.json``, as for the document store."""
    from tools.substrate import docbank_client
    from tools.substrate.docbank_backup import DocbankBackup
    client, settings = _docbank_client(root, url, api_key, api_key_file, BackupFailure)
    client.timeout = docbank_client.BACKUP_TIMEOUT  # a capture, verification or restore reads every byte
    return DocbankBackup(client, root=root, repo=repo if repo is not None else settings.get("backup_repo"),
                         vault_root=vault_root if vault_root is not None
                         else settings.get("vault_root", docbank_client.DEFAULT_VAULT_ROOT))


SUBSTRATE_FILE = "config/substrate.local.json"
PORTS = ("backup", "document_store", "extractor", "retriever")
MAX_SUBSTRATE = 4096


def settings(root):
    """The instance's backend choice from the ignored ``config/substrate.local.json``: ``{"backend": "local" |
    "docbank", "local_capabilities": [port, ...]}``. Without the file every port is ``local``. ``backend`` flips
    every port to docbank in one edit; ``local_capabilities`` names at most one port that stays ``local`` (the one
    per-capability exception). Anything else is a ``ValueError``; nothing is guessed."""
    path = Path(root) / SUBSTRATE_FILE
    if not path.exists() and not path.is_symlink():
        return {"backend": "local", "local_capabilities": []}
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SUBSTRATE:
            raise ValueError
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"{SUBSTRATE_FILE} must be a regular JSON file of at most {MAX_SUBSTRATE} bytes") from error
    kept = value.get("local_capabilities", []) if isinstance(value, dict) else None
    if (not isinstance(value, dict) or set(value) - {"backend", "local_capabilities"}
            or value.get("backend") not in ("local", "docbank") or not isinstance(kept, list)
            or len(kept) > 1 or any(item not in PORTS for item in kept)
            or (kept and value["backend"] != "docbank")):
        raise ValueError(f"{SUBSTRATE_FILE} holds backend (local or docbank) and at most one local_capabilities "
                         f"port of: {', '.join(PORTS)}")
    return {"backend": value["backend"], "local_capabilities": kept}


def configured(port, root):
    """The backend name the instance at ``root`` runs ``port`` on (see ``settings``)."""
    if port not in PORTS:
        raise ValueError(f"Unknown port: {port}")
    found = settings(root)
    return "local" if port in found["local_capabilities"] else found["backend"]


_BACKUPS = {"local": _local_backup, "docbank": _docbank_backup}
_DOCUMENT_STORES = {"local": _local_document_store, "docbank": _docbank_document_store}
_EXTRACTORS = {"local": _local_extractor, "docbank": _docbank_extractor}
_RETRIEVERS = {"local": _local_retriever, "docbank": _docbank_retriever}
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


def extractor(name="local", *, root=None, settings=None, **options) -> Extractor:
    """The extractor backend ``name``. ``root`` is the instance root (its policy and runtime; for docbank, its
    ``config/docbank.local.json``); ``settings`` are policy settings the caller already loaded, so a backend does not
    read them again; ``options`` are backend settings (docbank: ``url``, ``api_key``, ``api_key_file``, ``profile``)."""
    try:
        factory = _EXTRACTORS[name]
    except KeyError:
        raise ValueError(f"Unknown extractor backend: {name}") from None
    return factory(root, settings, **options)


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
    ``get``, the selection ``config``; ``docbank`` also takes ``db``, the published index path, and the reader's
    ``state``, and settings as for ``document_store``)."""
    try:
        factory = _RETRIEVERS[name]
    except KeyError:
        raise ValueError(f"Unknown retriever backend: {name}") from None
    return factory(**context)
