"""The ``docbank`` Retriever backend (Kata ghvn): section search fenced to the published Librarian snapshot.

Search is ``POST /api/v1/search`` with ``granularity=section`` and an explicit ``fence`` of docbank content
version IDs taken from the snapshot ``tools.substrate.docbank_snapshot`` published with the index (never a
docbank selection, filter or table). One request carries the whole confidence floor, up to the 65,536-version
search fence; nothing is truncated, sharded or widened. Reads (``get``, ``resolve``) pin the same exact
versions and read text with ``read_text_section``; claim corrections, confidence and integrity labels are the
Librarian's own read-time overlays, applied to what docbank returns.

Formats the daemon cannot read (images, HTML, anything its coverage does not qualify) are marked ``local`` in the
snapshot and never fenced: a search also runs the local FTS index over only those documents and merges the two
lists by rank position (``tools.substrate.docbank_routing``); absence needs both sides to miss; reads of a local
document use the local reader (``tools.substrate.docbank_local``).

Every refusal is a ``RetrieverFailure`` with a short code and a body-free message. The pieces are
``docbank_retriever`` (search, absence, the fence), ``docbank_reads`` (get, outline, resolve) and ``docbank_local``.
"""
import json
import re

from tools.context_index import context_index as index, corrections, flags as integrity_flags, snapshot as published
from tools.context_index import confidence, validity as document_validity
from tools.substrate import docbank_client, docbank_routing, docbank_snapshot
from tools.substrate.docbank_local import LocalSide
from tools.substrate.docbank_reads import Reads
from tools.substrate.errors import (
    BACKEND_CONFIG, COVERAGE_INCOMPLETE, FENCE_CAPACITY, FENCE_LEAK, NOT_LEXICAL, REFUSED, UNKNOWN_FILTER, VAULT_MISMATCH,
    RetrieverFailure, SubstrateFailure)
from tools.substrate.local_retriever import FILTERS as LOCAL_FILTERS, LocalRetriever
from tools.substrate.values import SearchHit, SearchResult

LEXICAL, HYBRID = "lexical", "hybrid"
FILTERS = LOCAL_FILTERS | {"mode", "min_similarity"}
MAX_FENCE = docbank_snapshot.MAX_FENCE
PAGE = 100  # docbank returns at most 100 results per request; the port's limit is 50, as for the local lane
NO_READABLE_TEXT = "no_readable_text"  # docbank's reason for a source of only tags, comments or white space
COVERAGE_CHUNK = 256  # coverage keeps a 4,096 bound and sends the versions in the URL
JSON = {"Content-Type": "application/json"}


class DocbankRetriever(LocalSide, Reads):
    name = "docbank"
    lanes = frozenset({LEXICAL, HYBRID})

    def __init__(self, client, *, connection, root, config=None, db=None, state=None, profile, as_of=None,
                 record=None):
        self.client, self.connection, self.root, self.config = client, connection, root, config
        self.state, self.profile, self.as_of = state or published.State(), profile, as_of
        if not isinstance(profile, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,127}", profile):
            raise RetrieverFailure(BACKEND_CONFIG, "The docbank retrieval profile is required (retrieval_profile or "
                                   "extraction_profile in config/docbank.local.json, or profile=)")
        self.record = record if record is not None else docbank_snapshot.load(db)
        self._check_generation()
        self.documents = {item["version_id"]: item for item in self.record["documents"]}
        self.by_path = {item["path"]: item for item in self.record["documents"]}
        self._rendition_cache = {}
        self._init_local()

    # -- the snapshot ---------------------------------------------------------------------------------------

    def _check_generation(self):
        metadata = dict(self.connection.execute("SELECT key,value FROM metadata"))
        wanted = {"published_at": metadata.get("published_at"), "manifest_hash": metadata.get("manifest_hash")}
        if self.record["generation"] != wanted:
            raise RetrieverFailure(docbank_snapshot.SNAPSHOT_REFUSED,
                                   "The docbank fence snapshot is not the one published with this index")

    def _call(self, method, path, *, body=None, expect=(200,), query=None):
        """One docbank request; a refusal becomes a ``RetrieverFailure`` (status and problem code only)."""
        try:
            response = self.client.send(method, path, query=query, headers=JSON if body is not None else None,
                                        body=None if body is None else json.dumps(body).encode())
        except SubstrateFailure as error:
            raise RetrieverFailure(error.code, str(error)) from error
        if response.status in expect:
            return response
        failure = docbank_client.refusal(response)
        code = docbank_client.problem_code(response)
        raise RetrieverFailure(VAULT_MISMATCH if code == "foreign_vault" else failure.code, str(failure))

    def pending(self):
        """What the snapshot does not cover: documents the manifest selects that are not published yet, and
        renditions left out because a later receipt holds their docbank node (``uncovered``)."""
        uncovered = self.record.get("uncovered", [])
        return {"uncovered_documents": len(uncovered), "uncovered_paths": uncovered[:published.LISTED],
                "pending_documents": len(self.state.pending), "pending_paths": self.state.pending[:published.LISTED],
                "stale_paths": self.state.listed(), "index_published_at": self.state.published_at}

    # -- the fence ------------------------------------------------------------------------------------------

    def _scope(self, filters):
        filters = dict(filters or {})
        unknown = sorted(set(filters) - FILTERS)
        if unknown:
            raise RetrieverFailure(UNKNOWN_FILTER, "Unknown retrieval filter: " + ", ".join(unknown))
        path = filters.get("path")
        versions = LocalRetriever._refusable(lambda: index.check_versions(filters.get("versions"))) \
            if "versions" in filters else None
        mode = filters.get("confidence", "include")
        if mode not in index.LOW_CONFIDENCE:
            raise RetrieverFailure(REFUSED, "--low-confidence must be one of " + ", ".join(index.LOW_CONFIDENCE))
        if path is not None:
            LocalRetriever._refusable(lambda: index.relative_name(path))
            if path not in self.by_path and path not in self.local_documents:
                raise RetrieverFailure(REFUSED, f"Search path is not in the selection: {path}")
            if path in self.state.stale:
                raise RetrieverFailure(REFUSED, f"Search path changed since publication (stale): {path}; run build")
        return path, versions, mode

    def _low_paths(self):
        """Documents that are low confidence at read time besides their stored level: an integrity flag or a
        validity window that is not current."""
        flagged = integrity_flags.load(self.connection)
        validity = document_validity.read(self.connection, self.root, self.as_of)
        return {*flagged.documents, *validity.not_current_paths(), *self._corrected()}, flagged, validity

    def _corrected(self):
        """Documents that carry an open claim correction: low confidence at read time, so below the ``exclude``
        floor as a whole (the fence is per version, not per section)."""
        snapshot = corrections.load(self.root)
        if snapshot is None:
            return set()
        store = corrections._store()
        return {record["target"]["path"] for record in snapshot.records
                if record["kind"] in store.OPENING and snapshot.status(record) == "open"}

    def fence(self, path=None, versions=None, tier="all"):
        """The exact version IDs of the snapshot a request may read, narrowed before any ranking: not stale,
        ``path`` and ``versions`` when given, and ``tier`` (``all``, ``normal`` or ``low``) by document confidence."""
        low, _, _ = self._low_paths()
        wanted = set(versions) if versions is not None else None
        chosen = []
        for item in self.record["documents"]:
            if item["path"] in self.state.stale or (path is not None and item["path"] != path):
                continue
            if wanted is not None and item["document_hash"] not in wanted:
                continue
            is_low = item["level"] == "low" or item["path"] in low
            if tier == "normal" and is_low or tier == "low" and not is_low:
                continue
            chosen.append(item["version_id"])
        return sorted(chosen)

    def _query(self, query, ids, *, mode, limit, min_similarity=None, tier=None, log=None):
        """One fenced section search; the whole fence goes in one request or the request is refused. ``log`` collects
        what each request actually did (its ``tier``, the requested and actual mode, degradations and coverage)."""
        if len(ids) > MAX_FENCE:
            raise RetrieverFailure(FENCE_CAPACITY, f"{len(ids)} versions exceed the {MAX_FENCE}-version search fence; "
                                   "nothing was truncated or split")
        body = {"query": query, "mode": mode, "profile": self.profile, "limit": limit, "granularity": "section",
                "fence": {"vault_uid": self.record["vault_uid"], "content_version_ids": ids}}
        if mode == LEXICAL:
            # An unquoted word also matches longer words and variants, which pushes exact matches down.
            body["query"] = " ".join(index.fts_term(term) for term in self._terms(query))
        if min_similarity is not None:
            body["min_similarity"] = min_similarity
        report = self._call("POST", "/api/v1/search", body=body).json()
        if log is not None:
            log.append({"tier": tier, "requested_mode": mode, "actual_mode": report.get("actual_mode"),
                        "degradations": sorted(report.get("degradations") or []), "coverage": report.get("coverage")})
        allowed = set(ids)
        for item in report.get("results", []):
            if item.get("content_version_id") not in allowed or item.get("vault_uid") != self.record["vault_uid"]:
                raise RetrieverFailure(FENCE_LEAK, "docbank returned a result outside the requested fence")
        return report

    # -- search -----------------------------------------------------------------------------------------------

    def search(self, query, *, limit, filters=None):
        if not 1 <= limit <= 50:
            raise RetrieverFailure(REFUSED, "--limit must be between 1 and 50")
        path, versions, floor = self._scope(filters)
        mode = (filters or {}).get("mode", LEXICAL)
        if mode not in (LEXICAL, HYBRID):
            raise RetrieverFailure(UNKNOWN_FILTER, "mode must be lexical or hybrid")
        minimum = (filters or {}).get("min_similarity")
        self._terms(query)
        tiers = {"include": ("all",), "exclude": ("normal",), "last": ("normal", "low")}[floor]
        reports, hits, actual, requests = [], [], None, []
        searched_local = bool(self.local_documents) and (path is None or path in self.local_documents)
        for tier in tiers:
            ids = self.fence(path, versions, tier)
            if not ids or len(hits) >= limit:
                continue  # an empty eligible set never reaches docbank, least of all unfenced
            report = self._query(query, ids, mode=mode, limit=limit - len(hits), min_similarity=minimum, tier=tier,
                                 log=requests)
            reports.append(report)
            actual = report["actual_mode"]
            hits.extend(self._hit(item, floor, actual) for item in report["results"])
        excluded = self._excluded(query, path, versions, mode, minimum, requests) if floor == "exclude" else None
        details = {}
        if self.local_documents:
            hits, excluded, details = self._merge(hits, excluded, query, limit, path, versions, floor, searched_local)
        actuals = {request["actual_mode"] for request in requests}  # one request that fell back makes the answer mixed
        actual = "mixed" if len(actuals) > 1 else actual
        lane = actual or (HYBRID if mode == HYBRID else LEXICAL)
        labels = [hit.record["_label"] for hit in hits]
        for hit in hits:
            hit.record.pop("_label")
        filtered = None
        if floor == "exclude" and not hits and excluded:
            filtered = {"classification": "low-confidence-excluded",
                        "caveat": "Matching sections exist but are all low confidence and were excluded; "
                                  "search with low_confidence include or last to read them with their reasons."}
        return SearchResult(
            hits=tuple(hits), lane=lane, mode=floor,
            confidence=confidence.summary(labels), excluded=excluded, filtered=filtered,
            as_of=self._as_of(), details={
                "requested_mode": mode, "actual_mode": actual or mode, "requests": requests, "similarity_floor": minimum,
                "snapshot": self.record["generation"], "vault_uid": self.record["vault_uid"],
                "degradations": sorted({d for r in reports for d in r.get("degradations", [])}),
                "coverage": [r.get("coverage") for r in reports], **details, **self.pending()})

    def _merge(self, docbank, excluded, query, limit, path, versions, floor, searched_local):
        """The docbank list and the local list as one, by rank position. Only a snapshot with local documents gets
        here: without any, the hits keep docbank's raw scores. ``details`` counts documents and hits per backend."""
        found, skipped = ([], 0) if not searched_local else self._local_search(query, limit, path, versions, floor)
        for hit in docbank:
            hit.record["backend"] = "docbank"
        merged = docbank_routing.fuse([docbank, found], floor)[:limit]
        total = (excluded or 0) + skipped if floor == "exclude" else None
        counts = docbank_snapshot.counts(self.record)
        backends = {name: {"documents": counts[name], "hits": sum(h.record["backend"] == name for h in merged),
                           "lane": lane}
                    for name, lane in (("docbank", "lexical or hybrid"), ("local", "lexical"))}
        backends["local"]["formats"] = counts["local_formats"]
        return merged, total, {"fusion": "reciprocal-rank", "backends": backends}

    @staticmethod
    def _terms(query):
        return LocalRetriever._refusable(lambda: index.query_terms(query))

    def _as_of(self):
        validity = document_validity.read(self.connection, self.root, self.as_of)
        return validity.as_of.isoformat() if validity.shown() else None

    def _excluded(self, query, path, versions, mode, minimum, log=None):
        """Matching sections the ``exclude`` floor left out, counted by one more fenced request over the low tier."""
        ids = self.fence(path, versions, "low")
        if not ids:
            return 0
        return len(self._query(query, ids, mode=mode, limit=100, min_similarity=minimum, tier="low-count",
                               log=log)["results"])

    def _hit(self, item, floor, actual):
        document = self.documents[item["content_version_id"]]
        located = item.get("locator")
        locator = document["path"] + ("#" + located["anchor_id"] if located and located["anchor_id"] else "")
        lexical, semantic = item.get("lexical_score"), item.get("semantic_score")
        score = float(lexical if lexical is not None else semantic if semantic is not None else item["score"])
        label, record = self._overlay(document, located, item.get("excerpt", ""))
        record = {"locator": locator, "path": document["path"],
                  "title": (located["heading_path"] or [""])[-1] if located else "", "role": "machine-rendition",
                  "line_start": located["line_start"] if located else None,
                  "line_end": located["line_end"] if located else None,
                  "excerpt": item.get("excerpt", "")[:600], "caveat": index.DISCOVERY,
                  "confidence": confidence.codes(label), "docbank": {
                      "node_id": item["node_id"], "content_version_id": item["content_version_id"],
                      "lexical_score": lexical, "semantic_score": semantic, "warnings": item.get("warnings", []),
                      "content_sha256": located["content_sha256"] if located else None}, **record,
                  "_label": label}
        return SearchHit(locator=locator, version_id=document["document_hash"], score=score, lane=actual,
                         excerpt=record["excerpt"], mode=floor, record=record)

    def _overlay(self, document, located, excerpt, detail=False):
        """The Librarian's read-time labels on a docbank hit: the document's stored level, the recorded integrity
        audit, declared validity and open claim corrections (a correction applies to a hit in its document that
        cites its anchor or whose excerpt holds its quoted claim)."""
        row = self.connection.execute("SELECT label FROM document_confidence WHERE path=?",
                                      (document["path"],)).fetchone()
        _, flagged, validity = self._low_paths()
        label = validity.apply(document["path"], flagged.apply(document["path"], json.loads(row[0])))
        extra = {}
        snapshot = corrections.load(self.root)
        if snapshot is not None:
            store = corrections._store()
            found = [record for record in snapshot.records if record["kind"] in store.OPENING
                     and record["target"]["path"] == document["path"]]
            opened = [r for r in found if snapshot.status(r) == "open"]
            if opened:  # the floor is per version, so an open correction makes every hit of its document low
                label = confidence.with_reason(label, "open-correction", [
                    f"{r['correction_id']} {r['kind']}: {r['summary']}" for r in opened])
            if found:  # a confirmed or retracted correction keeps its statement, source and resolution
                if detail:
                    extra["corrections"] = [corrections._entry(snapshot, r, None) for r in found]
                else:
                    extra["corrections"] = {
                        "open": [r["correction_id"] for r in opened],
                        "resolved": [r["correction_id"] for r in found if snapshot.status(r) != "open"],
                        "notice": "Read the locator with get to see each correction's claim, statement and source."}
        return label, extra

    # -- absence ----------------------------------------------------------------------------------------------

    def absence(self, query, *, filters=None):
        """Which query terms the fenced corpus holds, by the lexical lane only. A result whose ``actual_mode`` is
        not lexical, or a fence with a version docbank should have read and did not, is refused: it never reports
        absence. Versions with no readable text are passed over and counted in ``documents_without_text``."""
        path, versions, floor = self._scope(filters)
        if (filters or {}).get("mode", LEXICAL) != LEXICAL:
            raise RetrieverFailure(NOT_LEXICAL, "absence is answered by the lexical lane only")
        terms = list(dict.fromkeys(self._terms(query)))
        ids = self.fence(path, versions, "normal" if floor == "exclude" else "all")
        counts, sections = {}, set()
        for term in terms:
            found = self._lexical(term, ids) if ids else []
            counts[term] = len(found)
            sections.update((item["content_version_id"], (item.get("locator") or {}).get("anchor_id")) for item in found)
        bounded = any(count >= PAGE for count in counts.values())  # one request returns at most PAGE sections
        local_sections = 0
        if self.local_documents and (path is None or path in self.local_documents):
            seen, local_sections = self._local_presence(terms, path, versions, floor == "exclude")
            counts = {term: count + seen[term] for term, count in counts.items()}  # absent only when both miss
        absent = [term for term, count in counts.items() if not count]
        classification = ("absent-corpus" if len(absent) == len(terms)
                          else "absent-partial" if absent else "present-uncombined")
        # an absence over unread renditions would be a guess
        textless = self._require_complete(ids) if absent else 0
        return {"classification": classification, "terms": len(terms), "absent_terms": len(absent),
                "sections_matching_any": len(sections) + local_sections, "sections_matching_any_is_lower_bound": bounded,
                "scope": "path" if path is not None else "versions" if versions is not None else "selection",
                "caveat": index.ABSENCE[classification], "lane": LEXICAL,
                **({"documents_without_text": textless} if textless else {}), **self.pending()}

    def _lexical(self, query, ids):
        report = self._query(query, ids, mode=LEXICAL, limit=PAGE)
        if report.get("actual_mode") != LEXICAL:
            raise RetrieverFailure(NOT_LEXICAL, "docbank answered with a lane that is not lexical; no absence reported")
        return report["results"]

    def _require_complete(self, ids):
        """Refuse unless docbank read every fenced version. A version docbank refuses because it has no readable text
        (only tags, comments or white space) has nothing to read, so it does not block; returns how many there are."""
        return sum(self._without_text(ids[start:start + COVERAGE_CHUNK]) for start in range(0, len(ids), COVERAGE_CHUNK))

    def _without_text(self, ids):
        report = self._call("GET", "/api/v1/coverage", query=[
            ("profile", self.profile), ("vault_uid", self.record["vault_uid"]),
            *[("content_version_id", item) for item in ids]]).json()
        renditions = report.get("renditions", {})
        if renditions.get("complete") == renditions.get("total") == len(ids):
            return 0
        if len(ids) > 1:  # coverage counts but does not name the unread versions: halve until each stands alone
            middle = len(ids) // 2
            return self._without_text(ids[:middle]) + self._without_text(ids[middle:])
        selector = {"node_id": self.documents[ids[0]]["node_id"], "content_version_id": ids[0], "profile": self.profile}
        plan = self._call("POST", "/api/v1/processing/plans", body={"selector": selector}).json()
        if plan.get("rendition_ineligible_reason") != NO_READABLE_TEXT:
            raise RetrieverFailure(COVERAGE_INCOMPLETE, "docbank has not read every fenced version "
                                   "(renditions incomplete); absence cannot be reported")
        return 1
