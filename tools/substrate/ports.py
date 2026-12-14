"""The substrate ports as typed, runtime-checkable Protocols.

``Backup`` (``local_backup``) and ``Retriever`` (``local_retriever``) have a backend today. ``DocumentStore``
and ``Extractor`` are declared so their Katas (54rw, haa0) implement the same names; their signatures may be
refined there. Every method is body-free by contract: results hold hashes, counts and identifiers, never
source document text, except ``SearchHit.excerpt`` and extraction output, which are the point of those ports.
"""
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from tools.substrate.values import ChangePage, Rendition, SearchResult, Version


@runtime_checkable
class DocumentStore(Protocol):
    """Retained bytes, versions and their catalog records."""

    name: str

    def put(self, content: bytes, *, expected_sha256: str, provenance: Mapping[str, Any]) -> Version: ...

    def versions(self, document_id: str) -> Sequence[Version]: ...

    def get_version(self, version_id: str) -> Version: ...

    def read(self, version_id: str) -> bytes: ...

    def mark_superseded(self, version_id: str, superseded_by: str) -> Version: ...

    def verify_integrity(self, version_id: str) -> bool: ...

    def changes(self, cursor: str | None = None) -> ChangePage: ...


@runtime_checkable
class Extractor(Protocol):
    """Turns a retained version into a rendition, per format."""

    name: str

    def capabilities(self) -> Mapping[str, frozenset[str]]: ...

    def extract(self, version: Version, content: bytes, *, format: str) -> Rendition: ...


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
            expected_source_hash: str | None = None) -> Mapping[str, Any]: ...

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
