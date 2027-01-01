"""Named backends per port. Callers ask for a port by name instead of importing a backend module.

Every factory has the shape ``registry.<port>(name, *, root=...)``."""
import json
from pathlib import Path
import stat

from tools.substrate.errors import BackendChoiceError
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


def _local_document_store(root=None, **options):
    from tools.substrate.local_document_store import LocalDocumentStore  # lazy: it imports intake and the catalog
    if root is None:
        raise ValueError("The local document store needs an instance root")
    return LocalDocumentStore(root)


SUBSTRATE_FILE = "config/substrate.local.json"
PORTS = ("backup", "document_store", "extractor", "retriever")
MAX_SUBSTRATE = 4096
DOCBANK_REMOVED = (f"{SUBSTRATE_FILE} names the docbank backend, which is no longer supported: every port runs on "
                   f"the local backend. Delete the file (or set \"backend\" to \"local\") to continue")


def settings(root):
    """The instance's backend choice from the ignored ``config/substrate.local.json``: ``{"backend": "local"}``.
    Without the file every port is ``local``. A file that still names ``docbank`` (or a per-port exception) is
    refused with a ``BackendChoiceError`` (a ``ValueError``) that says so, so an instance never silently runs on another backend than the one
    its file asks for. Anything else is also a ``ValueError``; nothing is guessed."""
    path = Path(root) / SUBSTRATE_FILE
    if not path.exists() and not path.is_symlink():
        return {"backend": "local"}
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SUBSTRATE:
            raise ValueError
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise BackendChoiceError("backend-choice-invalid", f"{SUBSTRATE_FILE} must be a regular JSON file of at most {MAX_SUBSTRATE} bytes") from error
    if isinstance(value, dict) and value.get("backend") == "docbank":
        raise BackendChoiceError("docbank-no-longer-supported", DOCBANK_REMOVED)
    if not isinstance(value, dict) or set(value) - {"backend"} or value.get("backend") != "local":
        raise BackendChoiceError("backend-choice-invalid", f"{SUBSTRATE_FILE} holds only backend: local")
    return {"backend": "local"}


def configured(port, root):
    """The backend name the instance at ``root`` runs ``port`` on (always ``local``; see ``settings``)."""
    if port not in PORTS:
        raise ValueError(f"Unknown port: {port}")
    return settings(root)["backend"]


_BACKUPS = {"local": _local_backup}
_DOCUMENT_STORES = {"local": _local_document_store}
_EXTRACTORS = {"local": _local_extractor}
_RETRIEVERS = {"local": _local_retriever}
BACKENDS = {"backup": frozenset(_BACKUPS), "document_store": frozenset(_DOCUMENT_STORES),
            "extractor": frozenset(_EXTRACTORS), "retriever": frozenset(_RETRIEVERS)}


def backup(name="local", *, root=None, **options) -> Backup:
    """The backup backend ``name`` (``local``, which needs nothing)."""
    try:
        factory = _BACKUPS[name]
    except KeyError:
        raise ValueError(f"Unknown backup backend: {name}") from None
    return factory(root, **options)


def extractor(name="local", *, root=None, settings=None, **options) -> Extractor:
    """The extractor backend ``name``. ``root`` is the instance root (its policy and runtime); ``settings`` are
    policy settings the caller already loaded, so a backend does not read them again."""
    try:
        factory = _EXTRACTORS[name]
    except KeyError:
        raise ValueError(f"Unknown extractor backend: {name}") from None
    return factory(root, settings, **options)


def document_store(name="local", *, root=None, **options) -> DocumentStore:
    """The document store backend ``name``. ``root`` is the instance root, which the local backend needs."""
    try:
        factory = _DOCUMENT_STORES[name]
    except KeyError:
        raise ValueError(f"Unknown document store backend: {name}") from None
    return factory(root, **options)


def file_intake(root) -> FileIntake:
    """The local file intake (``submit_file``, ``stage_files``): catalog receipts for files and drops. It is
    the local backend by design (see ``ports.FileIntake``)."""
    return _local_document_store(root)


def retriever(name="local", **context) -> Retriever:
    """A retriever bound to what its backend needs (the local one takes ``connection``, ``root`` and, for
    ``get``, the selection ``config``)."""
    try:
        factory = _RETRIEVERS[name]
    except KeyError:
        raise ValueError(f"Unknown retriever backend: {name}") from None
    return factory(**context)
