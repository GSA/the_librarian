"""Candidate multi-file edition families and their validity declarations (``cohort editions``; Kata cmdj).

Separate files that are successive editions of one document (``Policy_v1.docx``, ``Policy_v2.docx``, a copy in
another folder) have no ``correction_of`` chain, so search cannot tell which is in force. This report finds
them offline and changes nothing: it lists families for review and, for families whose order is certain, the
``document-validity-v1`` declarations (``effective_to`` and ``superseded_by`` on each older edition) that
``validity intake`` accepts. Originals are never deselected or deleted.

Two ingested documents join one family only when their extracted text confirms it:

* the same normalized file stem (version, date and ``copy`` markers removed) and at least ``min_similarity``
  (default 0.6) of their lines in common (``2 * shared / (lines + lines)``, repeated lines by multiplicity); or
* a different stem and at least ``CROSS_SIMILARITY`` (0.9) in common, found through each document's longest
  lines, so a renamed copy is not missed by filename matching. A generic stem alone never makes a family.

Documents with identical content are one *edition*. Editions are ordered by an explicit version in the file
name (``v2``, ``rev3``, ``version 4``) when all have one, else by effective date (``cohort document-dates``
bases), and the family is ``ordered`` only when every available signal agrees. An older edition's declaration
ends the day before the next edition's date, so it needs that date: an ordered family without one is
``ordered-undated`` (counted, no declaration), and an unordered or conflicting family is listed, never declared.
Receipts that already carry a validity declaration are left as they are.
"""
from collections import Counter
from datetime import date
from pathlib import Path
import re

from . import edition_dates
from .contracts import require

SCHEMA = "librarian-editions-report/1"
MIN_SIMILARITY = 0.6
CROSS_SIMILARITY = 0.9
BUCKET_LIMIT = 50  # a stem or fingerprint line shared by more documents than this is too generic to group by
FINGERPRINT_LINES = 5
MIN_FINGERPRINT = 20  # characters: shorter lines (headings, "Yes") are not distinctive
MAX_SUCCESSORS = 16
_VERSION = re.compile(r"(?:^|[\s._-])(?:v|ver|version|rev|revision)[\s._-]?(\d{1,4})(?:\.(\d{1,4}))?(?=$|[\s._-])", re.I)
_DATE = re.compile(r"(?<!\d)(?:\d{4}[-_.]\d{2}[-_.]\d{2}|\d{8})(?!\d)")
_NOISE = re.compile(r"\b(?:copy|final|draft|archive|old|new)\b|\(\d+\)", re.I)


def split_name(path):
    """``(normalized stem, version tuple or None)`` of an inbox path's file name."""
    name = Path(path.replace("!/", "/")).name
    stem = name.rsplit(".", 1)[0] if "." in name else name
    found = _VERSION.search(" " + stem)
    version = None if found is None else (int(found.group(1)), int(found.group(2) or 0))
    stem = _DATE.sub(" ", _VERSION.sub(" ", " " + stem))
    stem = re.sub(r"[^a-z0-9]+", " ", _NOISE.sub(" ", stem.lower())).strip()
    return stem, version


def similarity(first, second):
    total = sum(first.values()) + sum(second.values())
    return 1.0 if total == 0 else 2 * sum((first & second).values()) / total


def _fingerprints(lines):
    distinct = sorted({line.strip() for line in lines if len(line.strip()) >= MIN_FINGERPRINT},
                      key=lambda line: (-len(line), line))
    return distinct[:FINGERPRINT_LINES]


class _Sets:
    def __init__(self):
        self.parent = {}

    def find(self, item):
        while self.parent.setdefault(item, item) != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def join(self, first, second):
        self.parent[self.find(first)] = self.find(second)


def _pairs(documents):
    """Candidate pairs ``(first, second, needed similarity)``: same stem, or a shared distinctive line."""
    pairs = {}
    by_stem, by_line = {}, {}
    for number, document in enumerate(documents):
        if document["stem"]:
            by_stem.setdefault(document["stem"], []).append(number)
        for line in document["fingerprints"]:
            by_line.setdefault(line, []).append(number)
    for cross, buckets in ((False, by_stem), (True, by_line)):
        for numbers in buckets.values():
            if 1 < len(numbers) <= BUCKET_LIMIT:  # a bucket any larger is a generic name or boilerplate line
                for index, first in enumerate(numbers):
                    for second in numbers[index + 1:]:
                        if documents[first]["sha256"] != documents[second]["sha256"]:
                            key = (first, second)  # a same-stem pair keeps the lenient threshold
                            pairs[key] = pairs[key] and cross if key in pairs else cross
    return pairs


def _families(documents, min_similarity):
    """Groups of document indexes that the text confirms as one family."""
    sets, joined = _Sets(), set()
    for (first, second), cross in _pairs(documents).items():
        if similarity(documents[first]["lines"], documents[second]["lines"]) >= (
                CROSS_SIMILARITY if cross else min_similarity):
            sets.join(first, second)
            joined.update((first, second))
    groups = {}
    for number in sorted(joined):
        groups.setdefault(sets.find(number), []).append(number)
    return list(groups.values())


def _editions(documents, members):
    """The distinct contents of a family: ``{sha256: {receipts, versions, dates, paths}}`` in receipt order."""
    found = {}
    for number in members:
        document = documents[number]
        edition = found.setdefault(document["sha256"], {"sha256": document["sha256"], "receipts": [],
                                                        "versions": set(), "dates": set(), "paths": []})
        edition["receipts"].append(document["receipt_id"])
        edition["paths"].append(document["path"])
        if document["version"] is not None:
            edition["versions"].add(document["version"])
        if document["date"] is not None:
            edition["dates"].add(document["date"])
    return list(found.values())


def order(editions):
    """``(ordered editions, status)``: ``ordered``, ``ordered-undated``, ``unordered`` or ``conflicting``."""
    by_version = all(len(e["versions"]) == 1 for e in editions) and len({min(e["versions"]) for e in editions}) == len(editions)
    by_date = all(e["dates"] for e in editions) and len({min(e["dates"]) for e in editions}) == len(editions)
    ranked = {}
    if by_version:
        ranked["version"] = sorted(editions, key=lambda e: min(e["versions"]))
    if by_date:
        ranked["date"] = sorted(editions, key=lambda e: min(e["dates"]))
    if not ranked:
        return editions, "unordered"
    if len(ranked) == 2 and ranked["version"] != ranked["date"]:
        return editions, "conflicting"
    chosen = ranked.get("version") or ranked["date"]
    dated = all(e["dates"] for e in chosen)
    increasing = dated and all(min(a["dates"]) < min(b["dates"]) for a, b in zip(chosen, chosen[1:]))
    return chosen, "ordered" if increasing else "ordered-undated"


def _declarations(chosen, held):
    drafts = []
    for older, newer in zip(chosen, chosen[1:]):
        end = edition_dates.previous_day(min(newer["dates"]))
        successors = newer["receipts"][:MAX_SUCCESSORS]
        for receipt in older["receipts"]:
            if receipt not in held:
                drafts.append({"kind": "declare", "receipt_id": receipt, "effective_to": end,
                               "superseded_by": successors,
                               "reason": f"Superseded by edition {successors[0]} effective {min(newer['dates'])} "
                                         "(offline edition-family report; reviewed before intake)."})
    return drafts


def report(root, *, min_similarity=MIN_SIMILARITY):
    """Candidate edition families among the ingested documents, with reviewable validity declarations.

    Returns ``{schema, counts, entries, declarations}`` and writes nothing."""
    require(isinstance(min_similarity, (int, float)) and 0 < min_similarity <= 1, "invalid_similarity")
    root = Path(root).resolve()
    held = edition_dates.declared_receipts(root)
    documents = []
    for row in edition_dates.rows(root, extracted=True):
        lines = edition_dates.text_lines(root, row)
        if not lines:
            continue
        stem, version = split_name(row["path"])
        found, basis, _ = edition_dates.document_date(root, row)
        documents.append({"receipt_id": row["receipt_id"], "path": row["path"], "sha256": row["sha256"],
                          "stem": stem, "version": version, "date": found, "basis": basis,
                          "lines": Counter(lines), "fingerprints": _fingerprints(lines)})
    counts = Counter(documents=len(documents))
    entries, drafts = [], []
    for members in _families(documents, min_similarity):
        chosen, status = order(_editions(documents, members))
        counts["families"] += 1
        counts[status.replace("-", "_")] += 1
        found = _declarations(chosen, held) if status == "ordered" else []
        drafts.extend(found)
        entries.append({"status": status, "editions": [
            {"receipts": e["receipts"], "paths": e["paths"], "versions": sorted(e["versions"]),
             "dates": sorted(e["dates"])} for e in chosen], "declarations": len(found)})
    names = ("documents", "families", "ordered", "ordered_undated", "unordered", "conflicting")
    counts["declarable"] = len(drafts)
    return {"schema": SCHEMA, "min_similarity": min_similarity,
            "counts": {name: counts[name] for name in (*names, "declarable")}, "entries": entries,
            "declarations": drafts}


write_declarations = edition_dates.write_declarations
