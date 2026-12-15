"""Value types the ports exchange. They follow the node / content-version / rendition model of document
banks but are owned here, so a backend maps its own records onto them and none leaks through a port."""
from dataclasses import dataclass, field
from typing import Any, Mapping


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
class Detection:
    """What a backend decides about bytes from content and name: the format it would read them as, or a
    short refusal code (``format`` None with a ``refusal``: not readable; both None: not a format it reads)."""
    format: str | None
    refusal: str | None = None


@dataclass(frozen=True)
class Rendition:
    """Text or structure derived from one version by a named engine.

    ``format`` is the format the bytes were read as, ``engine`` names the engine and its identity hash,
    ``sha256`` hashes the canonical encoding of ``payload`` and ``confidence_reasons`` holds the stable codes
    of ``tools.context_index.confidence`` (``converted-format``, ``machine-ocr``, ...). ``payload`` is the
    extracted structure itself (document text): it is left out of comparison and of ``repr``.
    """
    version_id: str
    format: str
    engine: str
    sha256: str
    confidence_reasons: tuple[str, ...] = ()
    payload: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)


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
