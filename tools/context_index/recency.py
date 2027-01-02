"""The one ranking rule for validity and edition recency (Kata cmdj).

Every lane of search that orders hits (the lexical BM25 lane now, the hybrid lane of Kata bdq2 next) passes its
candidates through ``rank``. Relevance stays the primary order; this rule only decides what relevance cannot:

* a ``current`` document ranks ahead of an ``expired`` or ``not_yet_effective`` one (never hidden: the hit keeps
  its ``validity``);
* hits whose relevance is exactly equal, or nearly equal within one edition family (documents linked by declared
  successors), are ordered newest effective date first when every one of them has a known date, and otherwise by
  catalog receipt number (ingest order, the previous tie-break), because an unknown date is never guessed;
* a document whose effective date is after ``as_of`` ranks after the editions already in force on that day.

A ``Candidate`` carries the relevance (higher is better; negate a BM25 score), validity state, receipt number,
family key and a callable giving the effective timestamp, so a lane can look dates up only for tied hits.
"""
from collections import namedtuple
from datetime import date, datetime, timezone

CURRENT = "current"
NEAR = 0.02  # relative relevance difference that still counts as a near-tie inside one edition family
BASES = ("declared-validity", "collector-effective-at", "explicit-document-date", "catalog-ingested-at")
Candidate = namedtuple("Candidate", "item relevance state receipt family effective")


def normalize(value):
    """``YYYY-MM-DDTHH:MM:SSZ`` for a date or timestamp string (a bare date is its midnight UTC), else None."""
    if not isinstance(value, str):
        return None
    try:
        if len(value) == 10:
            return date.fromisoformat(value).isoformat() + "T00:00:00Z"
        stamp = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return stamp.replace(tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tied(first, second):
    if first.relevance == second.relevance:
        return True
    gap = abs(first.relevance - second.relevance)
    return (first.family is not None and first.family == second.family
            and gap <= NEAR * max(abs(first.relevance), abs(second.relevance)))


def _by_edition(group, as_of):
    """``group`` (tied hits) newest effective date first, else newest receipt first."""
    if len(group) < 2:
        return group
    dates = [normalize(member.effective()) for member in group]
    if any(stamp is None for stamp in dates):
        return sorted(group, key=lambda member: member.receipt, reverse=True)
    limit = None if as_of is None else normalize(as_of)
    dated = sorted(zip(dates, group), key=lambda pair: (pair[0], pair[1].receipt), reverse=True)
    if limit is not None:  # editions not yet in force on as_of follow the ones that were
        dated.sort(key=lambda pair: pair[0] > limit)
    return [member for _, member in dated]


def rank(candidates, as_of=None):
    """``candidates`` (``Candidate`` values) in rank order, as their ``item`` values; ``as_of`` is YYYY-MM-DD."""
    ordered = sorted(candidates, key=lambda member: -member.relevance)
    ordered.sort(key=lambda member: member.state != CURRENT)
    ranked, group = [], []
    for member in ordered:
        if group and (group[0].state != member.state or not _tied(group[0], member)):
            ranked.extend(_by_edition(group, as_of))
            group = []
        group.append(member)
    ranked.extend(_by_edition(group, as_of))
    return [member.item for member in ranked]
