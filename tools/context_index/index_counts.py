"""Readiness counts and exact statistics of a published index (Kata x9yz).

Kept out of ``context_index.py`` on purpose: that file is part of ``engine_fingerprint``, so editing it would
make every published index stale and force a rebuild. Nothing here is stored in the index or changes it.
"""
from tools.context_index import confidence, context_index as index


def readiness(connection):
    """Counts a readiness check can afford: documents, and documents per confidence level. Both come from
    per-document rows; no section, full-text or confidence-reason row is read."""
    counts = {"documents": connection.execute("SELECT count(*) FROM documents").fetchone()[0]}
    if index.has_table(connection, "document_confidence"):
        levels = dict(connection.execute("SELECT level,count(*) FROM document_confidence GROUP BY level"))
        counts["confidence"] = {"contract": confidence.CONTRACT,
                                **{level: levels.get(level, 0) for level in confidence.LEVELS}}
    return counts


def statistics(connection):
    """Exact documents, sections and confidence counts (with every low-confidence reason) of the snapshot
    ``connection`` holds. It scans the section table, so it is opt-in and slow on a large index."""
    return index.count_index(connection)
