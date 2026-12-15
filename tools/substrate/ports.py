"""The substrate ports as typed, runtime-checkable Protocols.

``Backup`` (``tools.substrate.local_backup``) and ``Extractor`` (``tools.substrate.local_extractor``) have a
``local`` backend today. ``DocumentStore`` and ``Retriever`` are declared so their Katas (54rw, qmpw) implement
the same names; their signatures may be refined there. Every method is body-free by contract: results hold hashes, counts and identifiers, never
source document text, except ``SearchHit.excerpt`` and extraction output, which are the point of those ports.
"""
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from tools.substrate.values import ChangePage, Detection, Rendition, SearchHit, Version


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
    """Section-level search and get. Absence is a separate, lexical-only operation."""

    name: str

    def search(self, query: str, *, limit: int, filters: Mapping[str, Any] | None = None) -> Sequence[SearchHit]: ...

    def get(self, locator: str) -> SearchHit: ...

    def absence(self, query: str, *, filters: Mapping[str, Any] | None = None) -> Mapping[str, Any]: ...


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
