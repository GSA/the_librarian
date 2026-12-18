"""The docbank backend's anchors for one golden rendition (Kata ghvn): retain it in a scratch daemon, have docbank
read it, and ask docbank's outline and citation resolver. Used by ``test_anchor_contract``'s docbank case."""
import hashlib
import json

from tests.docbank_retriever_fixture import PROFILE
from tools.context_index import anchors

JSON = {"Content-Type": "application/json"}


class DocbankAnchors:
    def __init__(self, daemon):
        from tools.substrate import registry
        self.store = registry.document_store("docbank", url=daemon.url, api_key=daemon.key)
        self.client, self.count, self.consent = self.store.client, 0, False

    def _post(self, path, body):
        return self.client.call("POST", path, headers=JSON, body=json.dumps(body).encode())

    def read(self, text):
        """``(docbank's outline and fallback anchors, docbank's rendition text)`` for one source document."""
        self.count += 1
        raw = text.encode()
        version = self.store.put(raw, expected_sha256=hashlib.sha256(raw).hexdigest(), provenance={
            "origin_key": f"receipt:anchors-{self.count:08d}-{hashlib.sha256(raw).hexdigest()[:8]}", "name": "case.md"})
        selector = {"node_id": int(version.document_id), "content_version_id": version.version_id, "profile": PROFILE}
        plan = self._post("/api/v1/processing/plans", {"selector": selector}).json()
        if not self.consent:
            self._post("/api/v1/processing/consent/grants", {"selector": selector, "plan_fingerprint": plan["fingerprint"]})
            self.consent = True
        self._post("/api/v1/processing/jobs", {"selector": selector, "plan_fingerprint": plan["fingerprint"],
                                               "consent": False})
        rendition = self._post("/api/v1/renditions/select", {"selector": selector, "max_bytes": 1 << 26})
        header, body = rendition.headers, rendition.body.decode()
        vault = self.client.call("GET", "/api/v1/vault").json()["vault_id"]
        citation = {"version": 1, "vault_uid": vault, "node_id": int(version.document_id),
                    "content_version_id": version.version_id, "content_sha256": version.sha256,
                    "rendition_attachment_id": header["X-Docbank-Rendition-Attachment"],
                    "build_id": header["X-Docbank-Rendition-Build"], "rendition_sha256": header["X-Docbank-Blob-Hash"],
                    "start": 0, "end": 1}
        sections, offset = [], 0
        while True:
            page = self._post("/api/v1/text-citations/outline", {"citation": citation, "offset": offset}).json()
            sections.extend(page["sections"])
            if "next_offset" not in page:
                break
            offset = page["next_offset"]
        return {"sections": sections, "fallback_anchors": self._fallbacks(citation, body)}, body

    def _fallbacks(self, citation, body):
        data = body.encode()
        front = len(data[:anchors.envelope_length(data)].decode())
        lines = body[front:].split("\n")
        headings = anchors.scan_lines(lines)
        end = headings[0]["first"] if headings else len(lines)
        found, start = [], front
        for number, line in enumerate(lines, 1):
            if number - 1 >= end:
                break
            if line.strip():
                resolved = self._post("/api/v1/text-citations/resolve", {
                    **citation, "start": start, "end": start + 1}).json()
                found.append({"line": number, "anchor_id": resolved["anchor_id"]})
            start += len(line) + 1
        return found
