"""The ``local`` Retriever backend: the existing FTS5 BM25 section search and exact packets, unchanged.

It wraps ``tools.context_index``: ``search`` runs the lexical lane (``context_index.lexical_search``, which
applies the path, version and confidence filters in SQL before ``LIMIT``), ``absence`` classifies a
zero-result query over the same lexical index, and ``get`` / ``get_many`` call the packet builders. It is
bound to one open read-only index connection, the instance ``root`` and, for ``get``, the selection config.
The only lane is ``lexical``; a future lane (Kata tk68) is a second backend or lane behind this port, and
``absence`` stays lexical-only whatever lanes exist.
"""
from tools.substrate.errors import (
    NO_CONFIG, REFUSED, RetrieverFailure, UNKNOWN_FILTER,
)
from tools.substrate.values import SearchHit, SearchResult

LEXICAL = "lexical"
FILTERS = frozenset({"path", "versions", "confidence"})


def _index():
    from tools.context_index import context_index
    return context_index


def _packets():
    from tools.context_index import packets
    return packets


def _resolution():
    from tools.context_index import resolution
    return resolution


class LocalRetriever:
    name = "local"
    lanes = frozenset({LEXICAL})

    def __init__(self, connection, *, root=None, config=None, as_of=None):
        """``as_of`` (YYYY-MM-DD, default today UTC) is the date declared validity windows are read at."""
        self.connection, self.root, self.config, self.as_of = connection, root, config, as_of

    def search(self, query, *, limit, filters=None):
        path, versions, mode = self._filters(filters)
        index = _index()
        found = self._refusable(lambda: index.lexical_search(
            self.connection, query, limit, path, root=self.root, low_confidence=mode, versions=versions,
            as_of=self.as_of))
        hits = tuple(
            SearchHit(locator=hit["locator"], version_id=version, score=score, lane=LEXICAL,
                      excerpt=hit["excerpt"], mode=mode, record=hit)
            for hit, score, version in zip(found["hits"], found["scores"], found["versions"]))
        return SearchResult(hits=hits, lane=LEXICAL, mode=mode, confidence=found["confidence"],
                            excluded=found["excluded"], filtered=found["filtered"], as_of=found["as_of"])

    def absence(self, query, *, filters=None):
        path, versions, mode = self._filters(filters)
        report = self._refusable(lambda: _index().classify_absence(
            self.connection, query, path, versions, mode))
        return {**report, "lane": LEXICAL}

    def get(self, locator, *, max_chars=30000, format="full", expected_source_hash=None, offset=None):
        packets = _packets()
        if format not in ("compact", "full"):
            raise RetrieverFailure(REFUSED, "get format must be compact or full")

        def read():
            packet = packets.packet(self.connection, self._selection(), locator, max_chars, root=self.root,
                                    expected_source_hash=expected_source_hash, offset=offset,
                                    as_of=self.as_of)
            return packets.compact_packet(packet) if format == "compact" else packet
        return self._refusable(read)

    def resolve(self, locator, *, expected_content_sha256=None, claim=None):
        """Which section ``locator`` names now (exact anchor or alias; with ``claim``, the one section that
        holds the quote when the anchor is gone), as ``tools.context_index.resolution`` states. Body-free."""
        return self._refusable(lambda: _resolution().resolve(
            self.connection, locator, expected_content_sha256=expected_content_sha256, claim=claim,
            root=self.root))

    def outline(self, locator):
        """The headings under a document or section with their locators and sizes (Kata rv07)."""
        return self._refusable(lambda: _packets().outline(self.connection, locator, root=self.root))

    def get_many(self, locators, *, max_chars=30000, format="compact", expected_source_hashes=None):
        return self._refusable(lambda: _packets().packet_many(
            self.connection, self._selection(), list(locators), max_chars, format_=format, root=self.root,
            expected_source_hashes=expected_source_hashes, as_of=self.as_of))

    def _selection(self):
        if self.config is None:
            raise RetrieverFailure(NO_CONFIG, "get needs the selection config this retriever was built without")
        return self.config

    @staticmethod
    def _filters(filters):
        filters = dict(filters or {})
        unknown = sorted(set(filters) - FILTERS)
        if unknown:
            raise RetrieverFailure(UNKNOWN_FILTER, "Unknown retrieval filter: " + ", ".join(unknown))
        return filters.get("path"), filters.get("versions"), filters.get("confidence", "include")

    @staticmethod
    def _refusable(call):
        """The index refuses a bad request with ``IndexError_``; surface it as the port's one failure type,
        keeping the message and the original as ``__cause__``."""
        error_type = _index().IndexError_
        try:
            return call()
        except error_type as error:
            raise RetrieverFailure(REFUSED, str(error)) from error
