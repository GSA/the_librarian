"""The substrate ports as typed, runtime-checkable Protocols.

``Backup`` (``tools.substrate.local_backup``), ``DocumentStore`` (``tools.substrate.local_document_store``; also ``docbank``) and
``Extractor`` (``tools.substrate.local_extractor``) and ``Retriever`` (``tools.substrate.local_retriever``)
have ``local`` backends today; every port is implemented. Signatures may still be refined. Every method is body-free by contract: results hold hashes, counts and identifiers, never
source document text, except ``SearchHit.excerpt`` and extraction output, which are the point of those ports.
"""
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from tools.substrate.values import ChangePage, Detection, Rendition, SearchResult, Version


@runtime_checkable
class DocumentStore(Protocol):
    """Retained bytes, versions and their catalog records.

    A version is one immutable byte content named by its SHA-256; a document is the chain of versions
    that supersede one another. A refusal raises ``tools.substrate.errors.DocumentStoreFailure`` with a
    short code. ``provenance`` is a mapping of the backend's declared fields; the local backend takes
    ``submission_id``, ``name``, ``format``, ``actor``, ``reason`` and optionally ``supersedes`` (a version
    ID, making the new version its successor) and ``origin_kind``/``origin_system``/``origin_locator``/
    ``origin_version``.
    """

    name: str

    def put(self, content: bytes, *, expected_sha256: str, provenance: Mapping[str, Any]) -> Version:
        """Retain ``content`` only when its SHA-256 equals ``expected_sha256``; putting the same document
        again returns the same version."""

    def versions(self, document_id: str) -> Sequence[Version]:
        """Every version of the document, oldest first."""

    def get_version(self, version_id: str) -> Version: ...

    def read(self, version_id: str) -> bytes:
        """The retained bytes, after checking them against the recorded hash."""

    def mark_superseded(self, version_id: str, superseded_by: str) -> Version:
        """Record that ``superseded_by`` replaces ``version_id``; repeating it changes nothing."""

    def verify_integrity(self, version_id: str) -> bool:
        """True when the retained bytes still match the recorded hash; never raises for a mismatch."""

    def changes(self, cursor: str | None = None, *, limit: int = 1000) -> ChangePage:
        """Version IDs written or superseded since ``cursor`` (None: from the beginning). A cursor the
        store cannot resume from raises ``cursor-expired``; it never silently restarts."""

    def audit_integrity(self, *, workers: int = 4, limit: int = 1000) -> Mapping[str, Any]:
        """Re-hash every retained file and report each mismatch; read-only."""


@runtime_checkable
class FileIntake(Protocol):
    """The local file intake: stage and register files (with their intake descriptors) in the catalog.

    This is not a ``DocumentStore`` method: a document bank has no ledger, receipt or descriptor, so only the
    ``local`` backend implements it (``registry.file_intake``). The one ingest path is
    drop -> ``FileIntake`` (catalog receipt) -> ``DocumentStore.put`` (a bank) -> identity-map bind."""

    def submit_file(self, path: Path, descriptor: Mapping[str, Any], *, known: Any = None) -> Mapping[str, Any]: ...

    def stage_files(self, items: Sequence[Any], known: Any = None) -> Sequence[Any]: ...


CAPABILITIES = ("detect", "retain", "metadata", "text", "pages")


@runtime_checkable
class Extractor(Protocol):
    """Turns a retained version into a rendition, per format.

    ``capabilities`` maps each format a backend claims to the subset of ``CAPABILITIES`` it claims for it:
    ``detect`` (recognises the format from bytes and name), ``retain`` (the rendition stays bound to the
    unchanged retained version), ``metadata`` (document-level properties), ``text`` and ``pages`` (text
    located by page). A claim is only as good as the fixture that exercises it (Kata efa2). ``available``
    is None when ``format`` can run in this runtime, else the short code that says why not. ``text``, ``pages``
    and ``metadata`` read what a rendition holds (``pages`` is empty for a format without pages). Failures
    raise ``tools.substrate.errors.ExtractionFailure``.

    The catalog lifecycle (``payload``, ``lifecycle``, ``reader_version``) is not part of the port: it is the local
    adapter's (``registry.local_extraction``), because intake's ledger publishes renditions from local extraction
    modules and a document bank does not publish into the catalog.
    """

    name: str

    def capabilities(self) -> Mapping[str, frozenset[str]]: ...

    def available(self, format: str) -> str | None: ...

    def detect(self, content: bytes, *, name: str) -> Detection: ...

    def engine(self, format: str) -> str: ...

    def extract(self, version: Version, content: bytes, *, format: str, name: str = "") -> Rendition: ...

    def text(self, rendition: Rendition) -> str: ...

    def pages(self, rendition: Rendition) -> Sequence[int]: ...

    def metadata(self, rendition: Rendition) -> Mapping[str, str]: ...


@runtime_checkable
class Retriever(Protocol):
    """Section-level search and exact get over qualified, selected content (Kata qmpw).

    ``lanes`` names the ranking lanes the backend can run; every hit and result reports the lane and mode
    actually used. ``search`` filters before it limits: ``filters`` may hold ``path`` (one selected
    document), ``versions`` (source SHA-256 hashes; only those versions' sections) and ``confidence``
    (``include``, ``last`` or ``exclude``). **Absence is a separate operation and is lexical-only**: a
    semantic or hybrid lane may rank, but only the exact lexical lane may report that terms are absent,
    so ``absence`` always names ``lane: "lexical"`` and never asserts that a fact does not exist.
    ``get`` and ``get_many`` return JSON-ready packets (exact spans, confidence, and the typed
    ``stale`` / ``superseded`` statuses); a refusal raises ``tools.substrate.errors.RetrieverFailure``."""

    name: str
    lanes: frozenset[str]

    def search(self, query: str, *, limit: int, filters: Mapping[str, Any] | None = None) -> SearchResult: ...

    def absence(self, query: str, *, filters: Mapping[str, Any] | None = None) -> Mapping[str, Any]: ...

    def get(self, locator: str, *, max_chars: int = 30000, format: str = "full",
            expected_source_hash: str | None = None, offset: int | None = None) -> Mapping[str, Any]: ...

    def outline(self, locator: str) -> Mapping[str, Any]: ...

    def resolve(self, locator: str, *, expected_content_sha256: str | None = None,
                claim: str | None = None) -> Mapping[str, Any]:
        """Which section a cited ``<path>#<anchor>`` names now; body-free. ``status`` is ``resolved`` (with the
        ``tier`` used, ``resolved_locator``, ``resolved_anchor`` and ``content_sha256``), ``stale`` (the
        section is found but ``expected_content_sha256`` no longer matches; ``current_content_sha256``), ``missing``
        (nothing matches; never a neighbouring section or the whole document) or ``superseded``. The local
        backend resolves an exact anchor or alias and, when the anchor is gone and ``claim`` is given, the one
        section that holds the quote (tier ``claim-quote``); a docbank backend maps the same statuses onto
        docbank's exact anchor and content-hash check (docbank#622q) and keeps the quote fallback here."""

    def get_many(self, locators: Sequence[str], *, max_chars: int = 30000, format: str = "compact",
                 expected_source_hashes: Mapping[str, str] | None = None) -> Mapping[str, Any]: ...


@runtime_checkable
class Backup(Protocol):
    """Verified store snapshots and portable whole-instance archives. Each method returns a JSON-ready
    report; a refusal raises ``tools.substrate.errors.BackupFailure`` with a short code."""

    name: str

    def create(self, root: Path, output: Path, *, exclude_archive_members: bool = False) -> dict[str, Any]: ...

    def verify(self, prefix: Path, *, workdir: Path | None = None) -> dict[str, Any]: ...

    def inspect(self, prefix: Path) -> dict[str, Any]: ...

    def inventory(self, root: Path) -> dict[str, dict[str, Any]]: ...

    def prune(self, root: Path, *, store: str = "all", apply: bool = False) -> dict[str, dict[str, Any]]: ...
