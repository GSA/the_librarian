"""The local side of the docbank Retriever (Kata 3yvr): documents docbank cannot read stay in the Librarian's index.

The fence snapshot (``tools.substrate.docbank_snapshot``) lists those documents under ``local``. This mixin of
``DocbankRetriever`` searches the local FTS index for exactly those paths, counts their terms for absence, and
reads them with the local reader. It never sends one of them to docbank, and it never lets the local index answer
for a document docbank serves: the search is scoped by the same temporary exclusion table a snapshot reader uses
for stale documents (``tools.context_index.snapshot.install``), so no index code or published index changes.
"""
from contextlib import contextmanager

from tools.context_index import context_index as index, snapshot as published
from tools.context_index.context_index import IndexError_, canonical_locator
from tools.substrate.local_retriever import LocalRetriever
from tools.substrate.values import SearchHit


class LocalSide:
    """Mixin: ``connection``, ``root``, ``config``, ``as_of``, ``state`` and ``record`` live on the retriever."""

    def _init_local(self):
        self.local_documents = {item["path"]: item for item in self.record.get("local", [])}
        self.local = LocalRetriever(self.connection, root=self.root, config=self.config, as_of=self.as_of)

    def _is_local(self, locator):
        try:
            return canonical_locator(locator, self.root).partition("#")[0] in self.local_documents
        except IndexError_:
            return False  # the docbank path refuses a malformed locator with its own message

    @contextmanager
    def _local_only(self, normal_only=False):
        """The index connection with every document docbank serves (and every stale or uncovered one) left out of
        its searches, restored on exit. ``normal_only`` also leaves out the local documents that are low
        confidence at read time (the ``exclude`` floor of an absence check)."""
        every = {row[0] for row in self.connection.execute("SELECT path FROM documents")}
        left = {*self.state.stale, *(every - set(self.local_documents))}  # only the local documents stay
        low = set()
        if normal_only:
            low, _, _ = self._low_paths()
            low = {item["path"] for item in self.local_documents.values()
                   if item.get("level") == "low" or item["path"] in low}
            left |= low
        reasons = dict(self.state.stale)
        self.connection.execute("CREATE TEMP TABLE IF NOT EXISTS stale_documents (path TEXT PRIMARY KEY, reason TEXT)")
        self.connection.execute("DELETE FROM temp.stale_documents")
        self.connection.executemany("INSERT INTO temp.stale_documents VALUES (?,?)",
                                    ((path, reasons.get(path, "docbank")) for path in sorted(left)))
        try:
            yield
        finally:
            published.install(self.connection, self.state)

    def _is_low(self, path):
        low, _, _ = self._low_paths()
        return self.local_documents[path].get("level") == "low" or path in low

    def _local_search(self, query, limit, path, versions, floor):
        """``(hits, excluded)`` of the local index over the local documents only, hits carrying their label."""
        with self._local_only():
            found = self.local.search(query, limit=limit, filters={
                "confidence": floor, **({"path": path} if path is not None else {}),
                **({"versions": versions} if versions is not None else {})})
        hits = []
        for hit in found.hits:
            record = dict(hit.record)
            level, reasons = record["confidence"]["level"], record["confidence"]["reasons"]
            record.update(backend="local", local={"bm25": hit.score},
                          _label={"level": level, "reasons": [{"code": code} for code in reasons]})
            hits.append(SearchHit(locator=hit.locator, version_id=hit.version_id, score=hit.score, lane=hit.lane,
                                  excerpt=hit.excerpt, mode=hit.mode, record=record))
        return hits, found.excluded or 0

    def _local_presence(self, terms, path, versions, normal_only=False):
        """``({term: sections}, sections matching any term)`` over the local documents only. A path the
        confidence floor leaves out is an empty scope, not a stale one."""
        if normal_only and path is not None and self._is_low(path):
            return dict.fromkeys(terms, 0), 0
        with self._local_only(normal_only):
            counts = self.local._refusable(lambda: index.term_presence(
                self.connection, terms, path, index.check_versions(versions)))
            matching = self.local.absence(" ".join(terms), filters={
                **({"path": path} if path is not None else {}),
                **({"versions": versions} if versions is not None else {})})["sections_matching_any"]
        return counts, matching

    # -- reads of a local document use the local reader -----------------------------------------------------

    def get(self, locator, **options):
        if self._is_local(locator):
            return self.local.get(locator, **options)
        return super().get(locator, **options)

    def resolve(self, locator, **options):
        if self._is_local(locator):
            return self.local.resolve(locator, **options)
        return super().resolve(locator, **options)

    def outline(self, locator):
        if self._is_local(locator):
            return self.local.outline(locator)
        return super().outline(locator)
