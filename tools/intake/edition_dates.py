"""Where each document's effective date comes from, and a dry run that counts them (``cohort document-dates``; Kata cmdj).

Ranking editions needs a date that is a fact, never a guess. Three sources exist, in this order:

* ``collector-effective-at``: the ``upstream_effective_at`` of a Collector evidence batch, held in the
  submission sidecar (``origin.collector``) next to the retained original;
* ``explicit-document-date``: one unambiguous ``Effective: YYYY-MM-DD`` (or ``Effective date`` / ``Effective from``)
  line among the first ``HEAD_LINES`` lines of the document's extracted text. Two different dates make the document
  ``ambiguous`` and it is not dated;
* ``catalog-ingested-at``: neither exists, so only receipt (ingest) order is known. It is counted, never turned into a date.

``report`` is read-only: it counts documents per basis and, with ``declarations``, lists ``document-validity-v1``
``effective_from`` declarations for the explicit-document-date entries (the Collector date is already in the sidecar and
reaches the index at its next build). Nothing is written to the ledger, the catalog or the validity store; the owner
reviews the files and decides whether to run ``validity intake``.
"""
from collections import Counter
from datetime import date, timedelta
import json
from pathlib import Path
import re

from . import docs, store, upload
from .contracts import IntakeError, decode, digest, require

SCHEMA = "librarian-document-dates-report/1"
HEAD_LINES = 40
TEXT_LIMIT = 16 * upload.MIB
BATCH = 100  # ``document-validity-v1`` files hold at most this many declarations
COLLECTOR, EXPLICIT, INGESTED = "collector-effective-at", "explicit-document-date", "catalog-ingested-at"
_EFFECTIVE = re.compile(
    r"^[\s>*#_|-]*effective(?:[ _]date|[ _]from)?[*_\s]*[:=][*_\s|]*(\d{4}-\d{2}-\d{2})[*_\s|.]*$", re.I)


def sidecar_origin(root, original):
    """The ``origin`` object of the submission sidecar beside the retained ``original``, else ``{}``."""
    if not original:
        return {}
    try:
        body = upload.read_file((Path(root) / original).with_name(upload.SIDECAR), upload.MIB)
        origin = decode(body)["origin"]
        return origin if isinstance(origin, dict) else {}
    except (IntakeError, OSError, KeyError, TypeError):
        return {}


def text_lines(root, row, limit=TEXT_LIMIT):
    """The extracted text lines of ``row``'s retained rendition, or None when it is missing or not the recorded one."""
    name, expected = row.get("rendition"), row.get("rendition_sha256")
    if not name or not expected:
        return None
    try:
        raw = upload.read_file(Path(root) / name, limit)
        if digest(raw) != expected:
            return None
        payload = decode(raw).get("payload") or {}
    except (IntakeError, OSError, AttributeError):
        return None
    if isinstance(payload.get("lines"), list):
        return [str(item.get("text", "")).rstrip("\r\n") for item in payload["lines"] if isinstance(item, dict)]
    if isinstance(payload.get("nodes"), list):
        return [item["paragraph_text"] for item in payload["nodes"] if isinstance(item, dict)
                and isinstance(item.get("paragraph_text"), str)]
    return None


def explicit_date(lines):
    """``(date, None)``, ``(None, "ambiguous")`` or ``(None, None)`` for the effective-date lines of ``lines``."""
    found = set()
    for line in (lines or [])[:HEAD_LINES]:
        match = _EFFECTIVE.match(line)
        if match:
            try:
                found.add(date.fromisoformat(match.group(1)).isoformat())
            except ValueError:
                return None, "ambiguous"
    if len(found) > 1:
        return None, "ambiguous"
    return (next(iter(found)), None) if found else (None, None)


def document_date(root, row):
    """``(YYYY-MM-DD or None, basis, note)`` for one ledger row; ``note`` is ``"ambiguous"`` when dates conflict."""
    collector = sidecar_origin(root, row["original"]).get("collector")
    stamp = collector.get("upstream_effective_at") if isinstance(collector, dict) else None
    if isinstance(stamp, str) and upload.TIMESTAMP.fullmatch(stamp):
        return stamp[:10], COLLECTOR, None
    found, note = explicit_date(text_lines(root, row))
    if found:
        return found, EXPLICIT, None
    return None, INGESTED, note


def rows(root, *, extracted=False):
    with store.locked(root) as c:
        require(docs.present(c), "document_dates_docs_unavailable")
        query = "SELECT system,path,sha256,receipt_id,original,rendition,rendition_sha256 FROM docs WHERE receipt_id IS NOT NULL"
        return [dict(r) for r in c.execute(query + (" AND rendition IS NOT NULL" if extracted else "") + " ORDER BY system,path")]


def declared_receipts(root):
    """Receipts that already carry an active validity declaration (none without a store)."""
    from tools.review_events import validity
    snapshot = validity.read(root)
    return set() if snapshot is None else set(snapshot.active)


def declaration(receipt, first, basis):
    return {"kind": "declare", "receipt_id": receipt, "effective_from": first,
            "reason": f"Effective date {first} read from the document itself (basis {basis}); reviewed dry-run output."}


def write_declarations(directory, drafts, stem="document-validity"):
    """``document-validity-v1`` files of at most ``BATCH`` declarations each; returns the file names written."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    names = []
    for number, start in enumerate(range(0, len(drafts), BATCH), 1):
        path = directory / f"{stem}-{number:04d}.json"
        path.write_text(json.dumps({"schema": "document-validity-v1", "declarations": drafts[start:start + BATCH]},
                                   indent=2, sort_keys=True) + "\n", encoding="utf-8")
        names.append(path.name)
    return names


def previous_day(value):
    return (date.fromisoformat(value) - timedelta(days=1)).isoformat()


def report(root):
    """Counts of documents by date basis, and the entries behind them: ``{schema, counts, entries, declarations}``."""
    root = Path(root).resolve()
    held = declared_receipts(root)
    counts, entries, drafts = Counter(), [], []
    for row in rows(root):
        found, basis, note = document_date(root, row)
        counts["documents"] += 1
        counts[basis] += 1
        if note:
            counts["ambiguous"] += 1
        entry = {"receipt_id": row["receipt_id"], "basis": basis, "effective_date": found, "note": note}
        entries.append(entry)
        if basis == EXPLICIT and row["receipt_id"] in held:
            counts["already_declared"] += 1
        elif basis == EXPLICIT:
            drafts.append(declaration(row["receipt_id"], found, basis))
    counts["declarable"] = len(drafts)
    names = [COLLECTOR, EXPLICIT, INGESTED, "ambiguous", "already_declared", "declarable", "documents"]
    return {"schema": SCHEMA, "counts": {name: counts[name] for name in names}, "entries": entries,
            "declarations": drafts}
