"""One hit per document in the top results of an unscoped search (Kata qbft).

Several sections of one document often fill the top ten and push other relevant documents out. ``OnePerDocument``
wraps any ``Retriever`` and changes only ``search``: it ranks a window of sections, keeps each document's best
section in rank order and returns ``limit`` documents at most. Every other operation, and a search scoped by
``path`` (which keeps every section), is the wrapped backend's own.

The selection is made after ranking, outside ``context_index.py`` on purpose: that file is part of
``engine_fingerprint``, so editing it would make every published index stale and force a rebuild. The wrapper
reads and writes only the port, so it serves the local and the docbank backend alike and no index changes.
"""
import dataclasses

from tools.context_index import confidence

WINDOW = 50  # sections ranked per call: the port's limit; documents are chosen among these
MORE = "more_in_document"


class OnePerDocument:
    """A ``Retriever`` whose unscoped ``search`` returns at most one hit per document."""

    def __init__(self, retriever):
        self.inner = retriever

    @property
    def name(self):
        return self.inner.name

    @property
    def lanes(self):
        return self.inner.lanes

    def __getattr__(self, name):  # absence, get, get_many, resolve, outline and whatever a backend adds
        return getattr(self.inner, name)

    def search(self, query, *, limit, filters=None):
        """The wrapped search, unless it is scoped to one ``path`` (every section stays) or ``limit`` is outside
        the port's range (the backend refuses it). Otherwise the best section of each of the first ``limit``
        documents, in rank order. A hit whose document matches in other sections carries ``more_in_document``:
        how many (at most ``WINDOW - 1``, so 49 means 49 or more). ``absence``, ``excluded``, ``filtered`` and
        ``as_of`` are the section search's; ``confidence`` describes the hits returned."""
        filters = dict(filters or {})
        if filters.get("path") is not None or not 1 <= limit <= WINDOW:
            return self.inner.search(query, limit=limit, filters=filters)
        found = self.inner.search(query, limit=WINDOW, filters=filters)
        best = {}
        for hit in found.hits:
            best.setdefault(hit.record["path"], hit)
        chosen = list(best.values())[:limit]
        kept = []
        for hit in chosen:
            others = len(self.inner.search(query, limit=WINDOW, filters={**filters, "path": hit.record["path"]}).hits) - 1
            record = {**hit.record, MORE: others} if others > 0 else hit.record
            kept.append(dataclasses.replace(hit, record=record))
        labels = [{"level": hit.record["confidence"]["level"],
                   "reasons": [{"code": code} for code in hit.record["confidence"]["reasons"]]} for hit in kept]
        return dataclasses.replace(found, hits=tuple(kept), confidence=confidence.summary(labels))
