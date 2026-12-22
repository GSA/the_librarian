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
from datetime import datetime, timezone
import hashlib
import json
import re
import time
import uuid

from tools.extraction import mhtml
from tools.intake import upload
from tools.substrate import docbank_client, identity_map
from tools.substrate.errors import (
    AMBIGUOUS_CHAIN, BACKEND_UNAVAILABLE, BINDING_REFUSED, CURSOR_EXPIRED, DIGEST_MISMATCH, DocumentStoreFailure,
    INTEGRITY_MISMATCH, INVALID_PROVENANCE, STALE_REVISION, INTAKE_NOT_API_ONLY, DAEMON_UPGRADE_REQUIRED, RECEIPT_CONFLICT, SUPERSESSION_REFUSED,
    UNKNOWN_DOCUMENT, UNKNOWN_VERSION)
from tools.substrate.values import ChangePage, Version

NOTE_PREFIX = "docbank-link:"  # the supersession note pins both versions: docbank-link:<predecessor>:<successor>
CLAIM_WAIT = 10.0  # seconds a put waits for the writer that claimed an origin directory to publish its file
CLAIM_STALE = 30.0  # an empty claimed directory older than this is an abandoned claim and may be taken over
COLLECTOR_KIND = "collector.receipt/v1"
LIBRARIAN_KIND = "librarian.receipt/v1"
EXTENSION = re.compile(r"\.[a-z0-9]{1,10}")
LINK = re.compile(re.escape(NOTE_PREFIX) + r"(?P<old>[0-9a-f-]{36}):(?P<new>[0-9a-f-]{36})")
ORIGIN_KEY = re.compile(r"(collector|receipt):[A-Za-z0-9._-]{1,200}")
PAGE = 500
# The media type a document's file name implies. docbank's processing plan refuses an ``application/octet-stream``
# source (``unsupported_media_type``), so a put names the type of the formats the Extractor port reads; any other
# name keeps the generic type.
GENERIC_TYPE, MHTML_TYPE = "application/octet-stream", "multipart/related"
MEDIA_TYPES = {
    ".txt": "text/plain", ".md": "text/markdown", ".pdf": "application/pdf", ".png": "image/png",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".mhtml": MHTML_TYPE, ".mht": MHTML_TYPE,
    ".odt": "application/vnd.oasis.opendocument.text", ".rtf": "application/rtf", ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".vsd": "application/vnd.visio", ".vsdx": "application/vnd.ms-visio.drawing.main+xml",
    ".json": "application/json", ".csv": "text/csv", ".yaml": "application/yaml", ".yml": "application/yaml",
}


def media_type(name, content=b""):
    """The media type ``name``'s extension implies (``application/octet-stream`` when it implies none). A ``.doc``
    that holds a MIME archive (a Confluence export) is ``multipart/related``, as the local reader detects it."""
    if "." not in str(name):
        return GENERIC_TYPE
    extension = "." + str(name).rpartition(".")[2].lower()
    if extension == ".doc" and mhtml.recognised(content):
        return MHTML_TYPE
    return MEDIA_TYPES.get(extension, GENERIC_TYPE)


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
            f"Content-Type: {media_type(name, content)}\r\n\r\n").encode()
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
        pin = None
        if artifact is not None:
            if self.root is None:
                raise DocumentStoreFailure(INVALID_PROVENANCE, "Binding an artifact needs the instance root")
            pin = identity_map.pin_of(self.root, artifact)
            if pin["role"] != "original":  # a rendition shares its original's receipt: it would collide with it
                raise DocumentStoreFailure(INVALID_PROVENANCE, "Only an original can be put; renditions stay local")
            if pin["blob_sha256"] != sha:
                raise identity_map._mismatch(pin, sha)
        provenance = self._identity(provenance, pin)
        origin_key, fact, ext = self._origin(provenance)
        supersedes = provenance.get("supersedes")
        bound = self._preflight(artifact, provenance, origin_key, supersedes, sha) if artifact is not None else None
        header = {"X-Docbank-Blob-Hash": sha, "X-Docbank-Blob-Size": str(len(content)),
                  "X-Docbank-Provenance": json.dumps(fact, sort_keys=True)}
        strict = bool(provenance.get("collector_receipt_id") or artifact)
        version = bound  # a bound artifact's retry writes nothing: the bank already holds its version
        for attempt in range(3):  # a concurrent write re-runs the whole decision against the new state
            if bound is not None:
                break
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

    def _preflight(self, artifact, provenance, origin_key, supersedes, sha):
        """Refuse, before any upload, a put that the catalog's binding of ``artifact`` would refuse afterwards: the
        bytes would be orphaned in the bank and a later rebind could be ambiguous. A bound artifact keeps its origin
        and collector receipt, its bound version keeps the predecessor it was written as the successor of, and its
        bound handle must still be a live version holding these bytes (else rebind first). Returns that bound
        version, which is the whole answer of a retry (the bank is not written), or None for an unbound artifact."""
        row = next((r for r in identity_map.bindings(self.root, backend_kind=self.name)
                    if r["artifact_id"] == artifact), None)
        if row is None:
            return None
        if row["origin_key"] != origin_key or row["collector_receipt_id"] != provenance.get("collector_receipt_id"):
            raise DocumentStoreFailure(BINDING_REFUSED, "The artifact is already bound under another origin or receipt")
        try:
            bound = self.get_version(row["backend_version_id"])
        except DocumentStoreFailure as error:
            if error.code in (UNKNOWN_VERSION, UNKNOWN_DOCUMENT):  # a re-seed or trash: a new upload would be an orphan
                raise DocumentStoreFailure(BINDING_REFUSED, "The artifact is bound to a handle the bank no longer holds; "
                                           "rebind it first") from None
            raise
        if bound.sha256 != sha:
            raise DocumentStoreFailure(BINDING_REFUSED, "The artifact is bound to a version holding other bytes")
        if supersedes is not None:
            try:
                predecessor = self.get_version(supersedes)
            except DocumentStoreFailure as error:
                if error.code in (UNKNOWN_VERSION, UNKNOWN_DOCUMENT):
                    return bound  # a retry needs no predecessor; the version stays what it was bound as
                raise
            if predecessor.superseded_by != bound.version_id and bound.version_id != supersedes:
                raise DocumentStoreFailure(BINDING_REFUSED, "The artifact is already bound as the successor of another version")
        return bound

    def _place(self, content, sha, header, fact, ext, origin_key, supersedes, artifact, strict):
        """One decision and write: the version that holds ``content`` for this receipt, from current state."""
        if supersedes is not None:
            node = self._node_of(supersedes)
        else:
            node = self._find(origin_key)
            if node is None:
                return self._first(content, header, ext, origin_key)
        current = self._node(node)
        if current.get("trashed_at") or not self._under_root(current):
            raise DocumentStoreFailure(UNKNOWN_DOCUMENT, "The node is not a live document of this vault root")
        chain = self._versions(node)
        ids = [v.version_id for v in chain]
        after = chain  # the versions this put may return: after ``supersedes`` when it names one
        if supersedes is not None:
            old = chain[ids.index(supersedes)]
            after = chain[ids.index(supersedes) + 1:]
            if old.superseded_by is not None:  # a successor in this node or, by a link, in another one
                # the recorded successor: a link pins it, so it need not be the next version of this node
                successor = next((v for v in after if v.version_id == old.superseded_by), None) \
                    or self.get_version(old.superseded_by)
                # only an exact retry of the successor is allowed; a competing append is refused with no write
                if successor.sha256 != sha or not self._holds(successor, fact):
                    raise DocumentStoreFailure(SUPERSESSION_REFUSED, "The version already has a successor")
                return successor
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

    def _first(self, content, header, ext, origin_key):
        """The first version of an origin. The node directory is claimed with an exclusive ``mkdir`` (docbank answers
        ``exists`` to every other writer), so two first puts of one origin cannot both upload: the loser waits for
        the winner's file and then writes as a later version. Raises ``_Stale`` so the caller decides again."""
        directory, mine = self._claim(origin_key)
        if not mine:
            deadline = time.monotonic() + CLAIM_WAIT
            while time.monotonic() < deadline:
                if self._find(origin_key) is not None:
                    raise _Stale()  # the winner published: decide again as an ordinary later version
                if not self._claim_alive(directory):
                    raise _Stale()  # the winner released (or lost) its claim: decide again, claiming it afresh
                time.sleep(0.1)
            if self._claim_age(directory) < CLAIM_STALE:
                raise DocumentStoreFailure(BACKEND_UNAVAILABLE, "Another writer holds this origin; retry the put")
            if not self._claim_alive(directory):
                raise _Stale()
            # An abandoned claim (no file, older than CLAIM_STALE): take it over. docbank offers no lease, so two
            # simultaneous takeovers are not serialised by the API (documented limitation).
        try:
            headers, body = _multipart("document" + ext, content)
            reply = self.client.call("POST", "/api/v1/uploads", expect=(200, 201), headers={**header, **headers},
                                     query={"parent_id": str(directory), "name": "document" + ext}, body=body).json()
        except BaseException:
            if mine:
                self._release(directory)
            raise
        return self._version(reply["node"]["id"], reply["node"]["current_version_id"])

    def _fail_claim(self):
        raise DocumentStoreFailure(BACKEND_UNAVAILABLE, "The origin's claim keeps changing; retry the put")

    def _claim(self, origin_key, attempts=3):
        """``(directory node id, True)`` when this call created the origin's directory, ``(id, False)`` when another
        writer already had."""
        path = node_dir(self.vault_root, origin_key)
        parts = path.strip("/").split("/")
        for index in range(len(parts)):
            current = "/" + "/".join(parts[:index + 1])
            response = self.client.send("POST", "/api/v1/path/mkdir", headers={"Content-Type": "application/json"},
                                        body=json.dumps({"path": current}).encode())
            last = index == len(parts) - 1
            if response.status in (200, 201):
                if last:
                    return response.json()["id"], True
                continue
            if response.status == 409 and docbank_client.problem_code(response) == "exists":
                if last:
                    found = self.client.send("GET", "/api/v1/path", query={"path": current})
                    if found.status == 404:  # the holder released it between our mkdir and this read: claim again
                        return self._claim(origin_key, attempts - 1) if attempts > 0 else self._fail_claim()
                    if found.status != 200:
                        raise docbank_client.refusal(found)
                    return found.json()["id"], False
                continue
            raise docbank_client.refusal(response)

    def _claim_alive(self, directory):
        """True while the claimed directory is a live node; a released (trashed) or removed claim is dead and nothing
        is ever uploaded to it."""
        response = self.client.send("GET", f"/api/v1/nodes/{directory}")
        if response.status in (404, 410):
            return False
        if response.status != 200:
            raise docbank_client.refusal(response)
        return not response.json().get("trashed_at")

    def _claim_age(self, directory):
        node = self._get(f"/api/v1/nodes/{directory}", UNKNOWN_DOCUMENT)
        try:
            modified = datetime.fromisoformat(node["modified_at"].replace("Z", "+00:00"))
        except (KeyError, ValueError, AttributeError):
            return 0.0
        return (datetime.now(timezone.utc) - modified).total_seconds()

    def _release(self, directory):
        """Best effort: trash an empty directory this writer claimed but could not fill, so a retry may claim it."""
        try:
            node = self._get(f"/api/v1/nodes/{directory}", UNKNOWN_DOCUMENT)
            self.client.send("POST", f"/api/v1/nodes/{directory}/trash", headers={"If-Match": str(node["revision"])})
        except DocumentStoreFailure:
            pass

    def _identity(self, provenance, pin):
        """``provenance`` with its receipt and origin identity checked, before any write: every field is well formed
        and agrees with the catalog pin of ``artifact_id`` and with each other."""
        upstream, collector = provenance.get("upstream_key"), provenance.get("collector_receipt_id")
        for name, value in (("upstream_key", upstream), ("collector_receipt_id", collector)):
            if value is not None and not (isinstance(value, str) and upload.COLLECTOR_ROOT[name].fullmatch(value)):
                raise DocumentStoreFailure(INVALID_PROVENANCE, "Malformed " + name)
        receipt = provenance.get("receipt_id")
        if pin is not None:
            if receipt is not None and receipt != pin["receipt_id"]:
                raise DocumentStoreFailure(INVALID_PROVENANCE, "receipt_id is not the receipt of the artifact")
            receipt = pin["receipt_id"]
        key = provenance.get("origin_key")
        if receipt is not None:
            expected = identity_map.origin_key(receipt, upstream)
            if key is not None and key != expected:
                raise DocumentStoreFailure(INVALID_PROVENANCE, "origin_key does not match the receipt and upstream key")
            key = expected
        elif isinstance(key, str) and key.startswith("collector:"):
            if upstream is not None and key != "collector:" + upstream:
                raise DocumentStoreFailure(INVALID_PROVENANCE, "origin_key does not match upstream_key")
            if not upload.COLLECTOR_ROOT["upstream_key"].fullmatch(key.partition(":")[2]):
                raise DocumentStoreFailure(INVALID_PROVENANCE, "A collector origin_key needs a well formed upstream key")
        elif upstream is not None:
            raise DocumentStoreFailure(INVALID_PROVENANCE, "upstream_key needs a collector origin_key")
        return {**provenance, "origin_key": key, **({"receipt_id": receipt} if receipt else {})}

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
        self._live_node(int(document_id), UNKNOWN_DOCUMENT)
        return self._versions(int(document_id), missing=UNKNOWN_DOCUMENT)

    def get_version(self, version_id):
        node = self._node_of(version_id)
        self._live_node(node, UNKNOWN_VERSION)
        return self._version(node, version_id)

    def _live_node(self, node_id, missing):
        """The node, when it is a live file below this store's vault root; else ``missing`` (a trashed document
        or one of another root is not this store's to read, verify, link or audit)."""
        node = self._get(f"/api/v1/nodes/{node_id}", missing)
        if not self._under_root(node):
            raise DocumentStoreFailure(missing, "The node is not a live document of this vault root")
        return node

    def read(self, version_id):
        self._known(version_id)
        self._live_node(self._node_of(version_id), UNKNOWN_VERSION)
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
        """Record that ``superseded_by`` replaces ``version_id``. Within one document this only confirms the next
        version. Between documents docbank links nodes (``PUT /nodes/{id}/superseded-by/{successor}``, one
        successor per node); the link's note pins the exact predecessor and successor versions, so appending a
        version to either document later does not move it. Every attempt re-reads the versions and links and
        writes under the node revision it read, so a concurrent append or link makes the write fail (HTTP 412)
        and the decision is made again; it is never applied to a changed node."""
        for attempt in range(3):
            old, new = self.get_version(version_id), self.get_version(superseded_by)
            if old.version_id == new.version_id:
                raise DocumentStoreFailure(SUPERSESSION_REFUSED)
            if old.document_id == new.document_id:
                chain = [v.version_id for v in self._versions(int(old.document_id))]
                if chain.index(new.version_id) == chain.index(old.version_id) + 1 and old.superseded_by == new.version_id:
                    return old
                raise DocumentStoreFailure(SUPERSESSION_REFUSED)
            node, target = int(old.document_id), int(new.document_id)
            current = self._node(node)
            successors = self._successors(node)
            if successors:
                if list(successors) == [target] and successors[target] == f"{NOTE_PREFIX}{old.version_id}:{new.version_id}":
                    return self.get_version(version_id)  # the exact link is already recorded (a retry or a race)
                raise DocumentStoreFailure(SUPERSESSION_REFUSED, "The document already has another replacement")
            if self._versions(node)[-1].version_id != old.version_id:
                raise DocumentStoreFailure(SUPERSESSION_REFUSED)  # an older version already has its successor
            note = json.dumps({"note": f"{NOTE_PREFIX}{old.version_id}:{new.version_id}"}).encode()
            response = self.client.send("PUT", f"/api/v1/nodes/{node}/superseded-by/{target}", body=note, headers={
                "If-Match": str(current["revision"]), "Content-Type": "application/json"})
            if response.status == 200:
                return self.get_version(version_id)
            failure = docbank_client.refusal(response)
            if failure.code == STALE_REVISION and attempt < 2:
                continue
            if response.status == 404:  # a node vanished (trashed) between the reads and the write
                raise DocumentStoreFailure(UNKNOWN_VERSION, "A document of the link is no longer in the bank") from None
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
        if cursor is not None and (not isinstance(cursor, str) or not cursor):
            raise DocumentStoreFailure(CURSOR_EXPIRED, "An empty or malformed cursor is not a place to resume from")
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
            nodes += [(item["node_id"], item["path"]) for item in page["items"]
                      if item["path"].startswith(self.vault_root + "/")]  # not a file named like the root itself
            cursor = page.get("next_cursor")
            if not cursor:
                break

        def check(item):
            node_id, path = item
            try:
                self._live_node(node_id, UNKNOWN_DOCUMENT)
                found = self._check(node_id, path)
                self._live_node(node_id, UNKNOWN_DOCUMENT)  # trashed while it was verified: not a clean result
                return found
            except DocumentStoreFailure as error:
                if error.code not in (UNKNOWN_DOCUMENT, UNKNOWN_VERSION):
                    raise
            # trashed, moved out of the root or removed since it was listed: never a clean result
            return [], [(("node", node_id), {"path": path, "kind": "original", "problem": "missing", "expected": None,
                                           "found": None, "backend": self.name})]
        with ThreadPoolExecutor(max(1, workers)) as pool:
            results = list(pool.map(check, nodes))
        seen = {version for versions, _ in results for version in versions}
        damaged = {version: entry for _, problems in results for version, entry in problems}
        items, bound_documents = [], set()
        if self.root is not None:
            rows = {r["artifact_id"]: r for r in identity_map.bindings(self.root, backend_kind=self.name)}
            bound_documents = {r["backend_document_id"] for r in rows.values()}
            listed, _, _ = identity_map.audit(self.root, self, limit=2 ** 31)
            for entry in listed:  # the catalog's entry replaces the bank-level one for the same version
                damaged.pop(rows[entry["record"]]["backend_version_id"], None)
                items.append(entry)
            seen |= {row["backend_version_id"] for row in rows.values()}
        for key in [k for k in damaged if isinstance(k, tuple)]:  # a vanished node, which has no version to count
            if str(key[1]) in bound_documents:
                del damaged[key]  # the catalog entry of its bound version reports it once
            else:
                seen.add(key)  # an unbound one is one checked document and one mismatch
        items = list(damaged.values()) + items
        return {"contract": "integrity-audit-v1", "backend": self.name, "checked": len(seen), "mismatches": len(items),
                "listed": min(len(items), limit), "clean": not items, "items": items[:limit]}

    def _check(self, node_id, path):
        """``([version ids], [(version id, mismatch)])`` of one node: every version enumerated, the head by the
        daemon's verify when it is still the head, and by hashing when a concurrent append moved it."""
        chain = self._versions(node_id)
        problems, report = [], self._verify(node_id)
        head = chain[-1]
        moved = report.get("version_id") not in (None, head.version_id)  # a concurrent append: hash what was listed
        if not moved and report["verified"] is not True:
            problems.append((head.version_id, {"path": path, "kind": "original",
                                               "problem": report.get("problem") or "hash-differs",
                                               "expected": report["blob_hash"], "found": report.get("computed_hash"),
                                               "backend": self.name}))
        for version in (chain if moved else chain[:-1]):  # what the head's verify does not reach
            try:
                self.read(version.version_id)
            except DocumentStoreFailure as error:
                if error.code != INTEGRITY_MISMATCH:
                    raise
                problems.append((version.version_id, {"path": path, "kind": "original", "problem": "hash-differs",
                                                      "expected": version.sha256, "found": None, "backend": self.name}))
        return [v.version_id for v in chain], problems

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
            **header, "If-Match": str(node["revision"]), "Content-Type": media_type(node.get("name", ""), content)})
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
            if self._live(item["successor_id"]):  # a trashed or foreign successor is no replacement of this store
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
        pinned = {}  # predecessor version id -> successor version id, from the link's note
        successor = None  # an unpinned link (made outside this backend) attaches to the newest version
        successors = self._successors(node_id)
        if len(successors) > 1:
            raise DocumentStoreFailure(AMBIGUOUS_CHAIN)
        if successors:
            [(target, note)] = successors.items()
            found = LINK.fullmatch(note)
            if found is not None and any(i["id"] == found["old"] for i in items) \
                    and any(v["id"] == found["new"] for v in self._all_versions(target)):
                pinned[found["old"]] = found["new"]
            else:
                successor = self._node(target)["current_version_id"]
        return [Version(item["id"], str(node_id), item["blob_hash"], item["size"],
                        pinned.get(item["id"]) or (items[index + 1]["id"] if index + 1 < len(items) else successor))
                for index, item in enumerate(items)]

    def _version(self, node_id, version_id):
        for version in self._versions(node_id):
            if version.version_id == version_id:
                return version
        raise DocumentStoreFailure(UNKNOWN_VERSION)

    def _verify(self, node_id):
        for attempt in range(2):
            node = self._node(node_id)
            if not self._under_root(node):  # trashed or moved since it was listed: the daemon would still verify it
                raise DocumentStoreFailure(UNKNOWN_DOCUMENT, "The node is not a live document of this vault root")
            response = self.client.send("POST", f"/api/v1/nodes/{node_id}/verify",
                                        headers={"If-Match": str(node["revision"])})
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
