"""Exact reads for the docbank Retriever (Kata ghvn): ``resolve``, ``get``, ``get_many`` and ``outline``.

A locator ``<rendition_path>#<anchor>`` names a document of the published snapshot and a docbank section anchor.
The snapshot pins the exact docbank content version, so a read never moves to a node's current version. docbank
decides the anchor (``POST /api/v1/text-citations/section`` with ``anchor_id`` and ``expected_content_sha256``,
docbank#622q); the Librarian adds the claim-quote fallback, the typed ``stale`` / ``superseded`` packets of the
snapshot readers (``packets``) and its read-time overlays. Text comes from ``read_text_section`` only.
"""
import hashlib
import json
import re

from tools.context_index import confidence, packets, resolution
from tools.context_index.context_index import IndexError_, canonical_locator, envelope, fail
from tools.substrate.errors import BACKEND_UNAVAILABLE, OUTLINE_CAPACITY, INTEGRITY_MISMATCH, REFUSED, RetrieverFailure

MAX_RENDITION = 64 << 20
PAGE_CHARS = 16000
OUTLINE_PAGE = 50
MAX_SECTIONS = 4097
UNESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")  # a Markdown backslash escape of ASCII punctuation


class Reads:
    """Mixin of ``DocbankRetriever``; ``_call``, ``documents`` and the snapshot state live there."""

    # -- one pinned version ---------------------------------------------------------------------------------

    def _citation(self, document):
        """The docbank citation base of the pinned version's rendition under the retrieval profile (cached)."""
        key = document["version_id"]
        if key not in self._rendition_cache:
            body = {"selector": {"node_id": document["node_id"], "content_version_id": key, "profile": self.profile},
                    "max_bytes": MAX_RENDITION}
            response = self._call("POST", "/api/v1/renditions/select", body=body)
            raw, header = response.body, response.headers
            if hashlib.sha256(raw).hexdigest() != header.get("X-Docbank-Blob-Hash") \
                    or header.get("X-Docbank-Content-Version") != key:
                raise RetrieverFailure(INTEGRITY_MISMATCH, "docbank rendition bytes do not match their identity")
            self._rendition_cache[key] = {
                "version": 1, "vault_uid": self.record["vault_uid"], "node_id": document["node_id"],
                "content_version_id": key, "content_sha256": document["source_sha256"],
                "rendition_attachment_id": header["X-Docbank-Rendition-Attachment"],
                "build_id": header["X-Docbank-Rendition-Build"], "rendition_sha256": header["X-Docbank-Blob-Hash"],
                "start": 0, "end": 1}
        return self._rendition_cache[key]

    def _section(self, document, anchor=None, expected=None, section=None, offset=0):
        body = {"citation": self._citation(document), "offset": offset, "max_chars": PAGE_CHARS}
        if section is not None:
            body["section"] = section
        else:
            body["anchor_id"] = anchor
        if expected is not None:
            body["expected_content_sha256"] = expected
        return self._call("POST", "/api/v1/text-citations/section", body=body, expect=(200, 404, 409))

    def _outline(self, document):
        entries, offset = [], 0
        while True:
            page = self._call("POST", "/api/v1/text-citations/outline",
                              body={"citation": self._citation(document), "offset": offset}).json()
            entries.extend(page["sections"])
            if len(entries) > MAX_SECTIONS:  # never hand back part of an outline as the whole of it
                raise RetrieverFailure(OUTLINE_CAPACITY, f"The document has more than {MAX_SECTIONS} sections; "
                                       "docbank's outline is not read in part")
            if "next_offset" not in page:
                return entries
            offset = page["next_offset"]

    def _text(self, document, entry):
        """The whole text of an outline entry, in pages, each checked against its own hash."""
        parts, offset = [], 0
        while True:
            response = self._section(document, section={"start": entry["start"], "end": entry["end"]}, offset=offset)
            if response.status != 200:
                raise RetrieverFailure(BACKEND_UNAVAILABLE, f"docbank refused a section read (HTTP {response.status})")
            page = response.json()
            if hashlib.sha256(page["text"].encode()).hexdigest() != page["text_sha256"]:
                raise RetrieverFailure(INTEGRITY_MISMATCH, "docbank section text does not match its hash")
            parts.append(page["text"])
            if page["complete"]:
                return "".join(parts)
            offset = page["next_offset"]

    # -- resolve --------------------------------------------------------------------------------------------

    def _document_of(self, requested):
        path = requested.partition("#")[0]
        return self.by_path.get(path)

    def resolve(self, locator, *, expected_content_sha256=None, claim=None):
        if expected_content_sha256 is not None and (not isinstance(expected_content_sha256, str)
                                                    or resolution.SHA256.fullmatch(expected_content_sha256) is None):
            raise RetrieverFailure(REFUSED, "Expected content hash must be 64 lowercase hexadecimal characters (SHA-256)")
        if claim is not None and (not isinstance(claim, str) or not resolution._normalize(claim)):
            raise RetrieverFailure(REFUSED, "A claim to follow must be a nonempty string")
        return self._refusable(lambda: self._resolve(locator, expected_content_sha256, claim))

    def _resolve(self, locator, expected, claim):
        requested = canonical_locator(locator, self.root)
        document = self._document_of(requested)
        path, _, anchor = requested.partition("#")
        if document is None:
            superseded = packets.superseded_packet(self.connection, requested, root=self.root, command="resolve")
            if superseded is None:
                fail(f"Locator not indexed: {requested}; use search or select a manifest-listed section")
            return resolution._result(requested, "superseded", **{key: superseded[key] for key in (
                "superseded_by_receipt", "replacement_locator", "replacement_document_locator")})
        if path in self.state.stale:
            fail(f"Document changed since publication (stale): {path}; run build")
        if anchor:
            response = self._section(document, anchor=anchor, expected=expected)
            if response.status == 200:
                return self._found(requested, document, response.json(), expected)
            if response.status == 409:
                current = self._section(document, anchor=anchor).json()
                found = self._found(requested, document, current, None)
                found = {key: value for key, value in found.items() if key != "content_sha256"}
                found.update(status="stale", expected_content_sha256=expected,
                             current_content_sha256=current["content_sha256"])
                return found
        else:
            entry = self._outline(document)[0]
            return resolution._result(requested, "resolved", tier="anchor", resolved_locator=path, resolved_anchor="",
                                      content_sha256=entry["content_sha256"]) if expected in (None, entry["content_sha256"]) \
                else resolution._result(requested, "stale", tier="anchor", resolved_locator=path, resolved_anchor="",
                                        expected_content_sha256=expected, current_content_sha256=entry["content_sha256"])
        if claim is not None:
            found = self._by_quote(document, resolution._normalize(claim))
            if found is not None:
                return self._found(requested, document, found, expected, tier="claim-quote")
        return resolution._result(requested, "missing")

    def _found(self, requested, document, page, expected, tier=None):
        locator = document["path"] + ("#" + page["anchor_id"] if page["anchor_id"] else "")
        tier = tier or ("anchor" if page.get("resolved_by") != "alias" else "alias")
        found = resolution._result(requested, "resolved", tier=tier, resolved_locator=locator,
                                   resolved_anchor=page["anchor_id"], content_sha256=page["content_sha256"])
        if expected is not None and expected != page["content_sha256"]:
            found = {key: value for key, value in found.items() if key != "content_sha256"}
            found.update(status="stale", expected_content_sha256=expected, current_content_sha256=page["content_sha256"])
        return found

    def _by_quote(self, document, claim):
        """The one deepest section of the document whose text holds ``claim`` (docbank section page), else None:
        a quote in a child belongs to the child, a quote in several unrelated sections is never guessed."""
        entries = self._outline(document)[1:]
        holders = []
        for entry in entries:
            text = self._text(document, entry)
            inside = sorted((o["start"] - entry["start"], o["end"] - entry["start"]) for o in entries
                            if o is not entry and o["start"] >= entry["start"] and o["end"] <= entry["end"])
            own, cursor = [], 0
            for begin, end in inside:  # the section's own text: its descendants' ranges removed
                own.append(text[cursor:begin])
                cursor = max(cursor, end)
            own.append(text[cursor:])
            if claim in resolution._normalize(UNESCAPE.sub(r"\1", "\n".join(own))):  # docbank escapes punctuation
                holders.append(entry)
        if len(holders) != 1:
            return None
        return self._section(document, anchor=holders[0]["anchor_id"]).json()

    @staticmethod
    def _refusable(call):
        """The index helpers refuse with ``IndexError_``; surface it as the port's failure, keeping the cause."""
        try:
            return call()
        except IndexError_ as error:
            raise RetrieverFailure(REFUSED, str(error)) from error

    # -- get, get_many, outline -----------------------------------------------------------------------------

    def get(self, locator, *, max_chars=30000, format="full", expected_source_hash=None, offset=None):
        if format not in ("compact", "full"):
            raise RetrieverFailure(REFUSED, "get format must be compact or full")
        packet = self._refusable(lambda: self._packet(locator, max_chars, expected_source_hash, offset))
        return packets.compact_packet(packet) if format == "compact" else packet

    def _packet(self, locator, max_chars, expected, offset):
        if max_chars < 1:
            fail("--max-chars must be a positive integer")
        if offset is not None and (type(offset) is not int or offset < 0):
            fail("--offset must be a non-negative integer")
        if expected is not None:
            packets.validate_source_hash(expected)
        requested = canonical_locator(locator, self.root)
        document = self._document_of(requested)
        if document is None:
            superseded = packets.superseded_packet(self.connection, requested, root=self.root)
            if superseded is None:
                fail(f"Locator not indexed: {requested}; use search or select a manifest-listed section")
            return superseded
        path, _, anchor = requested.partition("#")
        reason = self.state.stale.get(path)
        if reason is not None:
            return packets.changed_packet(self.connection, requested, path, reason, root=self.root)
        if expected is not None and expected != document["document_hash"]:
            return packets.stale_packet(self.connection, requested, path, path, expected, root=self.root)
        entries = self._outline(document)
        entry = next((e for e in entries if e["anchor_id"] == anchor or e.get("heading_slug") == anchor), None)
        if entry is None or (anchor and entry["anchor_id"] != anchor
                             and sum(e.get("heading_slug") == anchor for e in entries) != 1):
            fail(f"Locator not indexed: {requested}; use search or select a manifest-listed section")
        text = self._text(document, entry)
        return self._assemble(document, entry, requested, text, max_chars, offset)

    def _assemble(self, document, entry, requested, text, max_chars, offset):
        path = document["path"]
        full = len(text)
        start = offset or 0
        if start > full or (start == full and full):
            fail(f"--offset {start} is beyond the end of the requested text ({full} characters)")
        shown = text[start:start + max_chars]
        if offset is None and full > max_chars:
            fail(f"Complete packet requires {full} characters; --max-chars is {max_chars}. Increase --max-chars to at "
                 "least " + str(full) + ", or select a narrower locator, or read it in pages with --offset. "
                 "No required context has been truncated.")
        label, extra = self._overlay(document, entry, text, detail=True)
        locator = path + ("#" + entry["anchor_id"] if entry["anchor_id"] else "")
        piece = {"locator": locator, "path": path, "title": entry["title_markdown"] or path, "role": "machine-rendition",
                 "source_hash": document["document_hash"], "line_start": entry["line_start"],
                 "line_end": entry["line_end"], "text": shown, "reasons": ["selected-section"], "confidence": label,
                 "docbank": {"node_id": document["node_id"], "content_version_id": document["version_id"],
                             "content_sha256": entry["content_sha256"]}, **extra}
        result = envelope(root=self.root, command="get", requested_locator=requested, locator=locator,
                          caveat="Exact source text of the pinned section only (no inherited or configured context), "
                                 "not a synthesized or verified answer.", characters=len(shown), confidence=confidence.summary([label]),
                          pieces=[piece], outbound_links=[])
        if offset is not None:
            end = start + len(shown)
            result["page"] = {"offset": start, "next_offset": None if end >= full else end, "complete": end >= full,
                              "total_characters": full, "context_characters": 0, "characters": len(shown)}
        return result

    def get_many(self, locators, *, max_chars=30000, format="compact", expected_source_hashes=None):
        locators = list(locators)
        self._refusable(lambda: packets.validate_many_limits(locators, max_chars))
        pins = expected_source_hashes or {}
        self._refusable(lambda: packets.validate_expected_hashes(locators, pins))
        if format not in ("compact", "full"):
            raise RetrieverFailure(REFUSED, "get-many format must be compact or full")
        requests, labels, characters, seen = [], [], 0, {}
        for locator in locators:
            original = self.get(locator, max_chars=max_chars, format="full", expected_source_hash=pins.get(locator))
            if original.get("status") in ("superseded", "stale"):
                body = packets.compact_packet(original) if format == "compact" else original
                requests.append({"request_ref": f"r{len(requests) + 1}", "input_locator": locator,
                                 "status": original["status"], "packet": {k: v for k, v in body.items() if k not in (
                                     "audience", "notice", "handling", "command", "as_of")}})
                continue
            for piece in original["pieces"]:
                key = (piece["path"], piece["line_start"], piece["line_end"], piece["text"])
                if key not in seen:
                    characters += len(piece["text"])
                    seen[key] = True
                labels.append(piece["confidence"])
            if characters > max_chars:
                raise RetrieverFailure(REFUSED, f"Combined unique source text exceeds --max-chars of {max_chars}; "
                                       f"requires at least {characters} characters. No required context has been truncated.")
            requests.append({"request_ref": f"r{len(requests) + 1}", "input_locator": locator,
                             "packet": packets.compact_packet(original) if format == "compact" else original})
        return envelope(root=self.root, command="get-many", format=f"qualified-many-{format}-v2",
                        characters=characters, confidence=confidence.summary(labels), requests=requests,
                        reference_notice="Each request carries its own packet; docbank pieces are not merged.")

    def outline(self, locator):
        def read():
            requested = canonical_locator(locator, self.root)
            document = self._document_of(requested)
            if document is None:
                superseded = packets.superseded_packet(self.connection, requested, root=self.root, command="outline")
                if superseded is None:
                    fail(f"Locator not indexed: {requested}; use search or select a manifest-listed section")
                return superseded
            path, _, anchor = requested.partition("#")
            if path in self.state.stale:
                return packets.changed_packet(self.connection, requested, path, self.state.stale[path], root=self.root,
                                              command="outline")
            entries = [e for e in self._outline(document)
                       if not anchor or e["anchor_id"] == anchor or e["anchor_id"].startswith(anchor + "/")]
            if anchor and not entries:
                fail(f"Locator not indexed: {requested}; use search or select a manifest-listed section")
            return envelope(root=self.root, command="outline", requested_locator=requested, path=path,
                            source_hash=document["document_hash"], title=path, section_count=len(entries),
                            caveat="Headings and sizes of exact docbank text; read a heading's locator with get.",
                            sections=[{"locator": path + ("#" + e["anchor_id"] if e["anchor_id"] else ""),
                                       "title": e["title_markdown"], "kind": "heading" if e["level"] else "document",
                                       "depth": e["level"], "line_start": e["line_start"], "line_end": e["line_end"],
                                       "characters": e["end"] - e["start"]} for e in entries])
        return self._refusable(read)
