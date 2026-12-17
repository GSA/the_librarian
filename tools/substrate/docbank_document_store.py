"""The ``docbank`` DocumentStore backend (Kata 34vb): a document bank reached only through its HTTP API.

One docbank **node** holds one upstream item: its path is derived from the join origin key
(``collector:<upstream_key>`` or ``receipt:<Librarian receipt id>``), so equal bytes from two origins are two
nodes and a re-collected item adds a **content version** to the same node. A ``Version`` is a docbank content
version (its UUID is the version ID), a document ID is the node ID, and a version's ``superseded_by`` is the
next version of its node or, for a node's newest version, the head of the node that replaced it
(``PUT /nodes/{id}/superseded-by/{successor}``). Every upload carries the atomic provenance fact of docbank#c9n0
(``source_kind``, ``source_description``, ``original_path``), so a version's receipt and origin are recoverable
from docbank alone (``receipt_versions``, used by ``docbank_publish.rebind_candidates``).

``put`` provenance: ``origin_key`` (or ``receipt_id`` with optional ``upstream_key``), optionally
``collector_receipt_id``, ``origin_locator``, ``name`` (its extension names the node's file),
``supersedes`` (a version ID whose node receives the new version) and ``artifact_id``, the catalog artifact to
bind in ``substrate_identity_map`` (needs ``root``). The pin is checked before any byte is sent and the bind is
refused when docbank's blob hash is not the pin. Every method is body-free except ``read``.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import re
import uuid

from tools.substrate import docbank_client, identity_map
from tools.substrate.errors import (
    AMBIGUOUS_CHAIN, BACKEND_UNAVAILABLE, CURSOR_EXPIRED, DIGEST_MISMATCH, DocumentStoreFailure,
    INTEGRITY_MISMATCH, INVALID_PROVENANCE, STALE_REVISION, INTAKE_NOT_API_ONLY, DAEMON_UPGRADE_REQUIRED, RECEIPT_CONFLICT, SUPERSESSION_REFUSED,
    UNKNOWN_DOCUMENT, UNKNOWN_VERSION)
from tools.substrate.values import ChangePage, Version

NOTE_PREFIX = "docbank-version:"  # the supersession note names the exact successor version
COLLECTOR_KIND = "collector.receipt/v1"
LIBRARIAN_KIND = "librarian.receipt/v1"
EXTENSION = re.compile(r"\.[a-z0-9]{1,10}")
ORIGIN_KEY = re.compile(r"(collector|receipt):[A-Za-z0-9._-]{1,200}")
PAGE = 500


def node_dir(vault_root, origin_key):
    """The directory of the node that holds ``origin_key``: stable, flat-ish and free of source names."""
    digest = hashlib.sha256(origin_key.encode()).hexdigest()
    return f"{vault_root.rstrip('/')}/{digest[:2]}/{digest[:32]}"


def _uuid(value):
    try:
        return str(uuid.UUID(value)) == value
    except (ValueError, AttributeError, TypeError):
        return False


def _multipart(name, content):
    boundary = "librarian-" + uuid.uuid4().hex
    head = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n").encode()
    return {"Content-Type": "multipart/form-data; boundary=" + boundary}, head + content + f"\r\n--{boundary}--\r\n".encode()


class _Stale(Exception):
    """A write lost a race (HTTP 412); nothing was written."""


class DocbankDocumentStore:
    name = "docbank"

    def __init__(self, client, *, root=None, vault_root=docbank_client.DEFAULT_VAULT_ROOT):
        self.client, self.root = client, root
        self.vault_root = docbank_client.check_vault_root(vault_root)
        response = client.send("GET", "/api/v1/restrictions")
        if response.status == 404:  # a daemon from before docbank PR 26 only has GET /api/v1/substrate
            raise DocumentStoreFailure(DAEMON_UPGRADE_REQUIRED, "The docbank daemon has no /api/v1/restrictions; "
                                       "upgrade it to a build with [intake] api_only")
        if response.status != 200:
            raise docbank_client.refusal(response)
        if response.json().get("intake_api_only") is not True:
            raise DocumentStoreFailure(INTAKE_NOT_API_ONLY, "The docbank daemon does not run with [intake] api_only = true; "
                                       "refusing to use it")

    # -- port ---------------------------------------------------------------------------------------------

    def put(self, content, *, expected_sha256, provenance):
        sha = hashlib.sha256(content).hexdigest()
        if sha != expected_sha256:
            raise DocumentStoreFailure(DIGEST_MISMATCH)
        artifact = provenance.get("artifact_id")
        if artifact is not None:
            if self.root is None:
                raise DocumentStoreFailure(INVALID_PROVENANCE, "Binding an artifact needs the instance root")
            pin = identity_map.pin_of(self.root, artifact)
            if pin["role"] != "original":  # a rendition shares its original's receipt: it would collide with it
                raise DocumentStoreFailure(INVALID_PROVENANCE, "Only an original can be put; renditions stay local")
            if pin["blob_sha256"] != sha:
                raise identity_map._mismatch(pin, sha)
            provenance = {"receipt_id": pin["receipt_id"], **provenance}
        origin_key, fact, ext = self._origin(provenance)
        supersedes = provenance.get("supersedes")
        header = {"X-Docbank-Blob-Hash": sha, "X-Docbank-Blob-Size": str(len(content)),
                  "X-Docbank-Provenance": json.dumps(fact, sort_keys=True)}
        strict = bool(provenance.get("collector_receipt_id") or artifact)
        for attempt in range(3):  # a concurrent write re-runs the whole decision against the new state
            try:
                version = self._place(content, sha, header, fact, ext, origin_key, supersedes, artifact, strict)
                break
            except _Stale:
                if attempt == 2:
                    raise DocumentStoreFailure(STALE_REVISION, "The node kept changing; retry the put") from None
        if version.sha256 != sha:
            raise DocumentStoreFailure(INTEGRITY_MISMATCH, "docbank holds other bytes than were sent")
        if artifact is not None:
            identity_map.bind(self.root, self, artifact, version, upstream_key=provenance.get("upstream_key"),
                              collector_receipt_id=provenance.get("collector_receipt_id"))
        return version

    def _place(self, content, sha, header, fact, ext, origin_key, supersedes, artifact, strict):
        """One decision and write: the version that holds ``content`` for this receipt, from current state."""
        node = self._node_of(supersedes) if supersedes is not None else self._find(origin_key)
        if node is None:
            headers, body = _multipart("document" + ext, content)
            reply = self.client.call("POST", "/api/v1/uploads", expect=(200, 201), headers={**header, **headers},
                                     query={"parent_path": node_dir(self.vault_root, origin_key),
                                            "name": "document" + ext}, body=body).json()
            return self._version(reply["node"]["id"], reply["node"]["current_version_id"])
        current = self._node(node)
        if current.get("trashed_at") or not self._under_root(current):
            raise DocumentStoreFailure(UNKNOWN_DOCUMENT, "The node is not a live document of this vault root")
        chain = self._versions(node)
        ids = [v.version_id for v in chain]
        after = chain  # the versions this put may return: after ``supersedes`` when it names one
        if supersedes is not None:
            after = chain[ids.index(supersedes) + 1:]
            if after:  # the version already has a successor: only an exact retry of it is allowed
                if after[0].sha256 != sha or not self._holds(after[0], fact):
                    raise DocumentStoreFailure(SUPERSESSION_REFUSED, "The version already has a successor")
                return after[0]
        held = self._retry_of(after, artifact, fact, sha, strict=strict)
        if held is not None:
            return held  # a retry of a receipt this node already holds converges, even after newer versions
        if supersedes is not None:
            for ancestor in self._held(chain[:ids.index(supersedes) + 1], fact):
                if ancestor.sha256 == sha:  # these bytes under this receipt are already the version or its ancestor
                    raise DocumentStoreFailure(SUPERSESSION_REFUSED, "A version cannot supersede itself or an ancestor")
                if strict:
                    raise DocumentStoreFailure(RECEIPT_CONFLICT, "The receipt already holds other bytes on this node")
        head = chain[-1]
        if supersedes is None and head.sha256 == sha and self._holds(head, fact):
            return head
        # a new upstream version, or the same bytes under another receipt: its own version
        reply = self._replace(current, header, content)
        return self._version(reply["node"]["id"], reply["version"]["id"])

    def _retry_of(self, chain, artifact, fact, sha, *, strict):
        """The version of ``node`` this receipt (or its already bound artifact) holds, when the put is a retry; a
        receipt that holds other bytes is refused (``receipt-conflict``) when ``strict`` (a real receipt's bytes
        never change). None when the receipt has no version on this node."""
        chain = {v.version_id: v for v in chain}
        if artifact is not None and self.root is not None:
            for row in identity_map.bindings(self.root, backend_kind=self.name):
                if row["artifact_id"] == artifact and row["backend_version_id"] in chain:
                    return chain[row["backend_version_id"]]
        held = [chain[item["content_version_id"]] for item in
                self.receipt_versions(fact["source_kind"], fact["source_description"])
                if item["active"] and item["content_version_id"] in chain]
        for version in held:
            if version.sha256 == sha:
                return version
        if held and strict:
            raise DocumentStoreFailure(RECEIPT_CONFLICT, "The receipt already holds other bytes on this node")
        return None

    def _held(self, versions, fact):
        """The ``versions`` docbank recorded ``fact``'s receipt against."""
        ids = {item["content_version_id"] for item in
               self.receipt_versions(fact["source_kind"], fact["source_description"]) if item["active"]}
        return [v for v in versions if v.version_id in ids]

    def _holds(self, version, fact):
        """True when docbank recorded ``fact``'s receipt against exactly ``version``."""
        return any(item["content_version_id"] == version.version_id and item["active"] for item in
                   self.receipt_versions(fact["source_kind"], fact["source_description"]))

    def versions(self, document_id):
        if not isinstance(document_id, str) or not document_id.isdigit():
            raise DocumentStoreFailure(UNKNOWN_DOCUMENT)
        return self._versions(int(document_id), missing=UNKNOWN_DOCUMENT)

    def get_version(self, version_id):
        return self._version(self._node_of(version_id), version_id)

    def read(self, version_id):
        self._known(version_id)
        response = self.client.send("GET", f"/api/v1/versions/{version_id}/content")
        if response.status == 404:
            raise DocumentStoreFailure(UNKNOWN_VERSION)
        if response.status == 500:  # a known version whose blob docbank cannot read back: not an outage
            raise DocumentStoreFailure(INTEGRITY_MISMATCH, "docbank cannot read the retained bytes")
        if response.status != 200:
            raise docbank_client.refusal(response)
        sha = hashlib.sha256(response.body).hexdigest()
        header = response.headers
        trailer = docbank_client.digest_header(response.trailers.get("content-digest"))
        if sha != header.get("X-Docbank-Blob-Hash") or str(len(response.body)) != header.get("X-Docbank-Blob-Size") \
                or header.get("X-Docbank-Content-Version") != version_id or trailer != sha:
            raise DocumentStoreFailure(INTEGRITY_MISMATCH, "docbank bytes do not match their recorded hash")
        return response.body

    def mark_superseded(self, version_id, superseded_by):
        old, new = self.get_version(version_id), self.get_version(superseded_by)
        if old.version_id == new.version_id:
            raise DocumentStoreFailure(SUPERSESSION_REFUSED)
        if old.document_id == new.document_id:
            chain = [v.version_id for v in self._versions(int(old.document_id))]
            if chain.index(new.version_id) == chain.index(old.version_id) + 1:
                return old
            raise DocumentStoreFailure(SUPERSESSION_REFUSED)
        node = int(old.document_id)
        if self._versions(node)[-1].version_id != old.version_id:
            raise DocumentStoreFailure(SUPERSESSION_REFUSED)  # an older version already has its successor
        successors = self._successors(node)
        if successors:
            if list(successors) == [int(new.document_id)] and old.superseded_by == new.version_id:
                return old  # the retry of the exact link already recorded
            raise DocumentStoreFailure(SUPERSESSION_REFUSED, "The document already has another replacement")
        note = json.dumps({"note": NOTE_PREFIX + new.version_id}).encode()
        for attempt in range(2):
            response = self.client.send("PUT", f"/api/v1/nodes/{node}/superseded-by/{new.document_id}",
                                        headers={"If-Match": str(self._node(node)["revision"]),
                                                 "Content-Type": "application/json"}, body=note)
            if response.status == 200:
                return self.get_version(version_id)
            failure = docbank_client.refusal(response)
            if failure.code == STALE_REVISION and attempt == 0:
                continue
            if docbank_client.problem_code(response) == "invalid_supersession":
                raise DocumentStoreFailure(SUPERSESSION_REFUSED, str(failure)) from None
            raise failure

    def verify_integrity(self, version_id):
        version = self.get_version(version_id)
        node = int(version.document_id)
        if self._versions(node)[-1].version_id != version.version_id:
            try:
                self.read(version_id)
            except DocumentStoreFailure as error:
                if error.code == INTEGRITY_MISMATCH:
                    return False
                raise
            return True
        return self._verify(node)["verified"] is True

    def changes(self, cursor=None, *, limit=1000):
        """Versions written or superseded since ``cursor`` (an opaque docbank change cursor). Directory and
        derivative events are skipped, so a page may span many events; a cursor from another vault, a malformed
        one or one past the head is ``cursor-expired``."""
        limit, found, position = max(1, limit), [], cursor
        while True:
            query = {"limit": str(PAGE), **({"after": position} if position else {})}
            response = self.client.send("GET", "/api/v1/changes", query=query)
            if response.status in (400, 410):
                raise DocumentStoreFailure(CURSOR_EXPIRED, f"docbank refused the cursor (HTTP {response.status})")
            if response.status != 200:
                raise docbank_client.refusal(response)
            events, result = [], None
            for line in response.body.splitlines():
                record = json.loads(line)
                if record.get("type") == "change":
                    events.append(record["change"])
                elif record.get("type") == "result":
                    result = record["cursor"]
                else:
                    raise DocumentStoreFailure(BACKEND_UNAVAILABLE, "docbank ended the change feed with an error")
            for event in events:
                for version_id in self._changed(event):
                    if version_id not in found:
                        found.append(version_id)
                position = event["cursor"]
                if len(found) >= limit:
                    return ChangePage(tuple(found), position)
            if len(events) < PAGE:
                return ChangePage(tuple(found), result or position or "")

    def audit_integrity(self, *, workers=4, limit=1000):
        """Re-verify every live document under the vault root and report each mismatch: the head of every node by
        ``POST /nodes/{id}/verify``, every older version by reading and hashing it, and (with an instance root)
        every bound blob against the catalog pin. A version is counted once however many ways it was checked, and
        a bound version that is also damaged is reported once, with its catalog record. Read-only."""
        nodes, cursor = [], None
        while True:
            page = self.client.call("GET", "/api/v1/documents", query={
                "path_prefix": self.vault_root + "/", "page_size": "250", **({"cursor": cursor} if cursor else {})}).json()
            nodes += [(item["node_id"], item["path"]) for item in page["items"]]
            cursor = page.get("next_cursor")
            if not cursor:
                break

        def check(item):
            node_id, path = item
            chain = self._versions(node_id)
            problems, report = [], self._verify(node_id)
            head = chain[-1]
            if report["verified"] is not True:
                problems.append((head.version_id, {"path": path, "kind": "original",
                                                   "problem": report.get("problem") or "hash-differs",
                                                   "expected": report["blob_hash"], "found": report.get("computed_hash"),
                                                   "backend": self.name}))
            for version in chain[:-1]:  # the history the head's verify does not reach
                try:
                    self.read(version.version_id)
                except DocumentStoreFailure as error:
                    if error.code != INTEGRITY_MISMATCH:
                        raise
                    problems.append((version.version_id, {"path": path, "kind": "original", "problem": "hash-differs",
                                                          "expected": version.sha256, "found": None,
                                                          "backend": self.name}))
            return [v.version_id for v in chain], problems
        with ThreadPoolExecutor(max(1, workers)) as pool:
            results = list(pool.map(check, nodes))
        seen = {version for versions, _ in results for version in versions}
        damaged = {version: entry for _, problems in results for version, entry in problems}
        items = []
        if self.root is not None:
            rows = {r["artifact_id"]: r for r in identity_map.bindings(self.root, backend_kind=self.name)}
            listed, _, _ = identity_map.audit(self.root, self, limit=2 ** 31)
            for entry in listed:  # the catalog's entry replaces the bank-level one for the same version
                damaged.pop(rows[entry["record"]]["backend_version_id"], None)
                items.append(entry)
            seen |= {row["backend_version_id"] for row in rows.values()}
        items = list(damaged.values()) + items
        return {"contract": "integrity-audit-v1", "backend": self.name, "checked": len(seen), "mismatches": len(items),
                "listed": min(len(items), limit), "clean": not items, "items": items[:limit]}

    # -- receipt lookup (docbank#c9n0) --------------------------------------------------------------------

    def receipt_versions(self, source_kind, source_description):
        """Every ``{node_id, content_version_id, blob_hash, active}`` docbank bound to that origin fact."""
        found, offset = [], 0
        while True:
            page = self.client.call("GET", "/api/v1/provenance/versions", query={
                "source_kind": source_kind, "source_description": source_description,
                "limit": "1000", "offset": str(offset)}).json()
            found += page["items"]
            offset += len(page["items"])
            if not page["items"] or offset >= page["total"]:
                return found

    def rebind_candidates(self):
        """What this bank now holds for each docbank binding of the catalog, found by receipt lookup alone
        (docbank#c9n0): the input of ``identity_map.rebind`` after a vault wipe or re-seed. A binding whose
        receipt matches no version with the pinned hash, or more than one, is left out and so reported
        ``unbound`` by the rebind."""
        found = []
        for row in identity_map.bindings(self.root, backend_kind=self.name):
            kind, description = ((COLLECTOR_KIND, row["collector_receipt_id"]) if row["collector_receipt_id"]
                                 else (LIBRARIAN_KIND, row["receipt_id"]))
            held = {(item["node_id"], item["content_version_id"]) for item in self.receipt_versions(kind, description)
                    if item["blob_hash"] == row["backend_blob_sha256"] and item["active"]
                    and self._live(item["node_id"])}
            if len(held) == 1:
                node, version = held.pop()
                found.append({"artifact_id": row["artifact_id"], "backend_document_id": str(node),
                              "backend_version_id": version,
                              "backend_blob_sha256": row["backend_blob_sha256"],
                              "source_sha256": row["source_sha256"], "origin_key": row["origin_key"],
                              "rendition_sha256": row["rendition_sha256"]})
        return found

    # -- helpers ------------------------------------------------------------------------------------------

    def _origin(self, provenance):
        key = provenance.get("origin_key")
        if key is None and isinstance(provenance.get("receipt_id"), str):
            key = identity_map.origin_key(provenance["receipt_id"], provenance.get("upstream_key"))
        if not isinstance(key, str) or ORIGIN_KEY.fullmatch(key) is None:
            raise DocumentStoreFailure(INVALID_PROVENANCE, "Provenance needs origin_key or receipt_id")
        collector = provenance.get("collector_receipt_id")
        receipt = provenance.get("receipt_id") or key.partition(":")[2]
        locator = provenance.get("origin_locator") or key
        fact = {"source_kind": COLLECTOR_KIND if collector else LIBRARIAN_KIND,
                "source_description": collector or receipt, "original_path": locator}
        if not all(isinstance(v, str) and v for v in fact.values()):
            raise DocumentStoreFailure(INVALID_PROVENANCE, "Provenance fields must be non-empty strings")
        suffix = "." + str(provenance.get("name", "")).rpartition(".")[2].lower() if "." in str(provenance.get("name", "")) else ""
        return key, fact, suffix if EXTENSION.fullmatch(suffix) else ""

    def _live(self, node_id):
        """True when ``node_id`` is a live file below this store's vault root (not trashed, not elsewhere)."""
        response = self.client.send("GET", f"/api/v1/nodes/{node_id}")
        if response.status in (404, 410):
            return False
        if response.status != 200:
            raise docbank_client.refusal(response)
        return self._under_root(response.json())

    def _under_root(self, node):
        """True for a live file node whose path is below this store's vault root (a trashed node has no path)."""
        path = node.get("path")
        return node.get("kind") == "file" and not node.get("trashed_at") and isinstance(path, str) \
            and path.startswith(self.vault_root + "/")

    def _known(self, version_id):
        if not _uuid(version_id):
            raise DocumentStoreFailure(UNKNOWN_VERSION)

    def _get(self, path, missing, **options):
        response = self.client.send("GET", path, **options)
        if response.status == 404:
            raise DocumentStoreFailure(missing)
        if response.status == 422 and docbank_client.problem_code(response) == "not_file":
            raise DocumentStoreFailure(missing)
        if response.status != 200:
            raise docbank_client.refusal(response)
        return response.json()

    def _node(self, node_id):
        return self._get(f"/api/v1/nodes/{node_id}", UNKNOWN_DOCUMENT)

    def _node_of(self, version_id):
        self._known(version_id)
        return self._get(f"/api/v1/versions/{version_id}", UNKNOWN_VERSION)["node_id"]

    def _find(self, origin_key):
        """The file node that holds ``origin_key``, or None when nothing was put for it yet."""
        response = self.client.send("GET", "/api/v1/path", query={"path": node_dir(self.vault_root, origin_key)})
        if response.status == 404:
            return None
        if response.status != 200:
            raise docbank_client.refusal(response)
        children = self._get(f"/api/v1/nodes/{response.json()['id']}/children", UNKNOWN_DOCUMENT)["items"]
        files = [child["id"] for child in children if child["kind"] == "file"]
        if len(files) > 1:
            raise DocumentStoreFailure(AMBIGUOUS_CHAIN, "More than one node holds one origin")
        return files[0] if files else None

    def _replace(self, node, header, content):
        response = self.client.send("PUT", f"/api/v1/nodes/{node['id']}/content", body=content, headers={
            **header, "If-Match": str(node["revision"]), "Content-Type": "application/octet-stream"})
        if response.status == 200:
            return response.json()
        failure = docbank_client.refusal(response)
        if failure.code == STALE_REVISION:
            raise _Stale()  # the caller re-reads the node and decides again; nothing was written
        raise failure

    def _successors(self, node_id):
        """``{successor node id: note}`` for the node's recorded replacements."""
        validity = self._get(f"/api/v1/nodes/{node_id}/validity", UNKNOWN_DOCUMENT)
        found = {}
        for item in validity.get("successors") or []:
            found[item["successor_id"]] = item.get("note") or ""
        return found

    def _all_versions(self, node_id, missing=UNKNOWN_VERSION):
        items, offset = [], 0
        while True:
            page = self._get(f"/api/v1/nodes/{node_id}/versions", missing, query={"limit": "1000", "offset": str(offset)})
            items += page["items"]
            offset += len(page["items"])
            if not page["items"] or offset >= page["total"]:
                return items

    def _versions(self, node_id, missing=UNKNOWN_VERSION):
        items = self._all_versions(node_id, missing)
        items.reverse()  # oldest first
        successor = None
        successors = self._successors(node_id)
        if len(successors) > 1:
            raise DocumentStoreFailure(AMBIGUOUS_CHAIN)
        if successors:
            [(target, note)] = successors.items()
            successor = self._node(target)["current_version_id"]
            if note.startswith(NOTE_PREFIX):  # the exact version this link was made to, kept across later versions
                named = note[len(NOTE_PREFIX):]
                if _uuid(named) and any(v["id"] == named for v in self._all_versions(target)):
                    successor = named
        return [Version(item["id"], str(node_id), item["blob_hash"], item["size"],
                        items[index + 1]["id"] if index + 1 < len(items) else successor)
                for index, item in enumerate(items)]

    def _version(self, node_id, version_id):
        for version in self._versions(node_id):
            if version.version_id == version_id:
                return version
        raise DocumentStoreFailure(UNKNOWN_VERSION)

    def _verify(self, node_id):
        for attempt in range(2):
            response = self.client.send("POST", f"/api/v1/nodes/{node_id}/verify",
                                        headers={"If-Match": str(self._node(node_id)["revision"])})
            if response.status == 200:
                return response.json()
            failure = docbank_client.refusal(response)
            if failure.code != STALE_REVISION or attempt:
                raise failure

    def _changed(self, event):
        """The version IDs one change event touches: a new file's first version, or every version of a node that gained one."""
        if event["kind"] not in ("created", "version_added"):
            return []
        response = self.client.send("GET", f"/api/v1/nodes/{event['node_id']}")
        if response.status in (404, 410):
            return []  # removed since
        if response.status != 200:
            raise docbank_client.refusal(response)
        node = response.json()
        if not self._under_root(node):  # a directory, a trashed node or one outside this store's root
            return []
        chain = self._versions(node["id"])
        if event["kind"] == "created":
            return [chain[0].version_id]
        return [v.version_id for v in chain]  # the event names no version: report the whole chain, losing none
