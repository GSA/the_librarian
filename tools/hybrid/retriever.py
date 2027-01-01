"""``HybridRetriever``: lexical BM25 and semantic passage candidates fused by RRF (Kata bdq2).

It wraps the ``local`` Retriever and changes only ``search``. ``filters["mode"]`` is ``lexical`` (the wrapped
search, untouched) or ``hybrid``. A hybrid request never falls back silently: without ready vectors, or when the
query cannot be embedded, it raises ``RetrieverFailure`` (code ``hybrid-unavailable``) saying what is missing.
``absence``, ``get``, ``get_many``, ``outline`` and ``resolve`` are the wrapped backend's, so absence stays lexical.

Fusion is over passages (``tools.hybrid.passages``): a lexical hit is keyed by the passage holding its first line,
so a passage both lanes found is one candidate. The lexical lane is the wrapped search, unchanged (its filters
and order are its own); the semantic lane applies the same boundaries before ranking, and a candidate below
``min_similarity`` is never returned.
"""
import dataclasses
import json

from tools.hybrid import fusion, semantic, store as vectors
from tools.hybrid.providers import EmbeddingFailure, embed_normalized
from tools.substrate.errors import REFUSED, RetrieverFailure
from tools.substrate.values import SearchHit

LEXICAL, HYBRID = "lexical", "hybrid"
MODES = (LEXICAL, HYBRID)
UNAVAILABLE = "hybrid-unavailable"
DEPTH = 50
EXCERPT = 600


class HybridRetriever:
    def __init__(self, inner, *, config, provider, db, root=None, as_of=None, mode=LEXICAL):
        self.inner, self.config, self.provider, self.db, self.root, self.as_of = (
            inner, config, provider, db, root, as_of)
        self.mode, self.details = mode, None
        self._readiness, self._queries, self.embedding_calls = None, {}, 0

    @property
    def name(self):
        return self.inner.name

    @property
    def lanes(self):
        return frozenset(self.inner.lanes) | {HYBRID}

    def __getattr__(self, name):  # absence, get, get_many, outline, resolve
        return getattr(self.inner, name)

    def readiness(self):
        if self._readiness is None:
            with vectors.readable(self.db) as store:
                self._readiness = vectors.readiness(self.inner.connection, store, self.config)
        return self._readiness

    def search(self, query, *, limit, filters=None):
        filters = dict(filters or {})
        mode = filters.pop("mode", self.mode)
        if mode not in MODES:
            raise RetrieverFailure(REFUSED, "mode must be one of " + ", ".join(MODES))
        if mode == LEXICAL:
            self.details = self.details or {"requested_mode": LEXICAL, "actual_mode": LEXICAL}
            return self.inner.search(query, limit=limit, filters=filters)
        if not 1 <= limit <= DEPTH:
            raise RetrieverFailure(REFUSED, "--limit must be between 1 and 50")
        state = self.readiness()
        if not state["ready"]:
            raise RetrieverFailure(UNAVAILABLE, (
                "hybrid search was requested but vectors are not ready (%d of %d documents and %d passages "
                "pending under fingerprint %s…); run `python -m tools.hybrid embed` or search with mode lexical" % (
                    state["documents_pending"], state["documents_in_scope"], state["passages_pending"],
                    state["fingerprint"][:12])))
        lexical = self.inner.search(query, limit=DEPTH, filters=filters)
        context = {}
        candidates, skipped = self._semantic(query, filters, context)
        return self._fuse(lexical, candidates, skipped, limit, filters.get("confidence", "include"), context["use"])

    def _vector(self, query):
        if query not in self._queries:
            try:
                self._queries[query] = embed_normalized(self.provider, [query])[0]
            except EmbeddingFailure as failure:
                raise RetrieverFailure(UNAVAILABLE, "hybrid search was requested but the query could not be "
                                                    f"embedded ({failure.code})") from failure
            self.embedding_calls += 1
        return self._queries[query]

    def _semantic(self, query, filters, context):
        from tools.context_index.context_index import IndexError_
        mode = filters.get("confidence", "include")
        try:
            allowed, low, corrected, labels = semantic.eligibility(
                self.inner.connection, self.root, filters.get("path"), filters.get("versions"), mode, self.as_of)
        except IndexError_ as error:
            raise RetrieverFailure(REFUSED, str(error)) from error
        context["use"] = semantic.Context(*labels)
        vector = self._vector(query)
        with vectors.readable(self.db) as store:
            return semantic.scan(store, self.config, vector, allowed, low, corrected, mode,
                                 path=filters.get("path"), depth=DEPTH)

    def _fuse(self, lexical, candidates, skipped, limit, mode, context):
        keys, entries, low = [], {}, set()
        with vectors.readable(self.db) as store:
            for hit in lexical.hits:
                start = hit.record.get("line_start")
                found = None if start is None else store.execute(
                    "SELECT locator FROM passages WHERE path=? AND line_start<=? AND line_end>=? "
                    "ORDER BY line_start DESC LIMIT 1", (hit.record["path"], start, start)).fetchone()
                key = found[0] if found else hit.locator
                if key in entries:
                    continue
                keys.append(key)
                entries[key] = {"hit": hit, "lexical_rank": len(keys)}
                if hit.record["confidence"]["level"] == "low":
                    low.add(key)
        ranked = []
        for rank, (similarity, path, locator, start, end, is_low) in enumerate(candidates, 1):
            ranked.append(locator)
            entry = entries.setdefault(locator, {"hit": None, "path": path, "start": start, "end": end})
            entry.update(similarity=round(similarity, 6), semantic_rank=rank)
            if is_low:
                low.add(locator)
        fused = fusion.fuse([keys, ranked], low=low, low_last=mode == "last")[:limit]
        hits = [self._hit(entries[key], key, score, lexical.mode, context) for key, score in fused]
        from tools.context_index import confidence
        labels = [{"level": hit.record["confidence"]["level"],
                   "reasons": [{"code": code} for code in hit.record["confidence"]["reasons"]]} for hit in hits]
        excluded = max(lexical.excluded or 0, skipped) if mode == "exclude" else None
        filtered = lexical.filtered if not hits else None
        if not hits and excluded and filtered is None:
            filtered = {"classification": "low-confidence-excluded",
                        "caveat": "Matching sections exist but are all low confidence and were excluded; "
                                  "search with low_confidence include or last to read them with their reasons."}
        details = {"requested_mode": HYBRID, "actual_mode": HYBRID, "similarity_floor": self.config.min_similarity,
                   "fusion": {"method": "rrf", "k": fusion.RRF_K}, "fingerprint": self.config.fingerprint,
                   "lexical_candidates": len(keys), "semantic_candidates": len(ranked)}
        self.details = self.details or details  # the first (unscoped) call of a command describes it
        return dataclasses.replace(lexical, hits=tuple(hits), lane=HYBRID, confidence=confidence.summary(labels),
                                   excluded=excluded, filtered=filtered, details=details)

    def _hit(self, entry, key, score, mode, context):
        hit = entry["hit"] or self._semantic_hit(entry, key, mode, context)
        trace = {name: entry[name] for name in ("lexical_rank", "semantic_rank", "similarity") if name in entry}
        return dataclasses.replace(hit, score=score, lane=HYBRID,
                                   record={**hit.record, "retrieval": {**trace, "rrf": round(score, 6)}})

    def _semantic_hit(self, entry, locator, mode, context):
        """The discovery record of a passage only the semantic lane found, labelled as the lexical lane labels."""
        from tools.context_index import confidence, contradictions, corrections, context_index as index
        connection = self.inner.connection
        row = connection.execute(
            "SELECT s.id,s.path,s.locator,s.title,d.role,d.hash,c.label,f.text FROM sections s "
            "JOIN documents d ON d.path=s.path JOIN document_confidence c ON c.path=s.path "
            "JOIN search_fts f ON f.rowid=s.id WHERE s.locator=?", (locator,)).fetchone()
        records = connection.execute(
            "SELECT s.locator,f.text FROM sections s JOIN search_fts f ON f.rowid=s.id WHERE s.path=? "
            "AND s.kind='extraction-record' AND s.line_start>=? AND s.line_end<=? ORDER BY s.line_start,s.id",
            (row["path"], entry["start"], entry["end"])).fetchall()
        text = "\n".join((item["text"] or "").strip() for item in records) or (row["text"] or "").strip()
        record = {"locator": row["locator"], "path": row["path"], "title": row["title"], "role": row["role"],
                  "line_start": entry["start"], "line_end": entry["end"], "excerpt": text[:EXCERPT],
                  "caveat": index.DISCOVERY}
        if len(records) > 1:  # the passage spans records: name its ends so get-many can read the whole span
            record["passage"] = {"first_locator": records[0]["locator"], "last_locator": records[-1]["locator"],
                                 "records": len(records)}
        label = context.checked.apply(row["path"], context.flagged.apply(row["path"], json.loads(row["label"])))
        covered = [item["id"] for item in connection.execute(
            "SELECT id FROM sections WHERE path=? AND line_start>=? AND line_end<=?",
            (row["path"], entry["start"], entry["end"]))]
        found = [placement for number in covered for placement in context.placed.get(number, ())]
        label = corrections.flag_hit(record, label, found)
        if context.checked.shown():
            record["validity"] = context.checked.view(row["path"])
        contradictions.flag_hit(record, [item for number in covered for item in context.disputed.get(number, ())])
        origin = confidence.origin_label(label)
        if origin is not None:
            record["origin"] = origin
        location = connection.execute("SELECT payload FROM rendition_locations WHERE locator=?", (locator,)).fetchone()
        if location:
            record["source_location"] = json.loads(location[0])
        return SearchHit(locator=locator, version_id=row["hash"], score=0.0, lane=HYBRID,
                         excerpt=record["excerpt"], mode=mode, record=record)
