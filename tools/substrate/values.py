"""Value types the ports exchange. They follow the node / content-version / rendition model of document
banks but are owned here, so a backend maps its own records onto them and none leaks through a port."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Document:
    """A stable identity for a source document across its versions."""
    document_id: str
    name: str
    current_version_id: str | None = None


@dataclass(frozen=True)
class Version:
    """One immutable byte content of a document, named by its SHA-256."""
    version_id: str
    document_id: str
    sha256: str
    size: int
    superseded_by: str | None = None


@dataclass(frozen=True)
class Rendition:
    """Text or structure derived from one version by a named engine."""
    version_id: str
    format: str
    engine: str
    sha256: str
    confidence_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class SearchHit:
    """A section-level result: where it is, the raw score and the lane that produced it."""
    locator: str
    version_id: str
    score: float
    lane: str
    excerpt: str = ""


@dataclass(frozen=True)
class ChangePage:
    """A page of the change feed; ``cursor`` resumes after it."""
    changes: tuple[str, ...]
    cursor: str
