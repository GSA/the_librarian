"""The published docbank fence snapshot (Kata ghvn): which exact docbank content versions the Librarian serves.

At publication the Librarian derives, from the published index and ``substrate_identity_map``, one docbank content
version per selected rendition and writes them as a private, checksummed file beside the index
(``<index>.docbank-fence.json``, the same atomic ``signed_json`` writer the integrity report uses). It adds no
docbank table and no metadata filter: a search sends these IDs as the HTTP ``fence``. The file binds the vault
identity, the index generation (``published_at`` and manifest hash) and, per document, the receipt, artifact, node,
source hash and index pin it was derived from. A refused publication leaves the previous file in place, so readers
keep serving the last valid one and report additions as pending.

A docbank node holds one fenced version: when several selected renditions are bound to one node, the one from the
later receipt is fenced and the others are listed as ``uncovered`` (path only) instead of refusing publication.
Readers derive the confidence floors from ``documents``; a snapshot written with a ``floors`` key still loads.

Each selected document is marked ``docbank`` or ``local`` here (``tools.substrate.docbank_routing``). A ``local``
document (an image, HTML, or any format the daemon's coverage does not qualify for text) is listed under ``local``
with its format and needs no docbank binding: the Librarian serves it from its own index and never fences it.

A document docbank has not read under the retrieval profile (it refused the file, or has not reached it yet) is
``local`` too, with the kind ``docbank-unread``: the Librarian's own text answers for it until a later publication
finds it read. So every fenced version was read when the snapshot was written, and ``read_by`` names the profile
that read them. An absence check compares that profile's fingerprint instead of asking about each version again.

Binding problems refuse publication: a selected rendition with no docbank binding, a binding whose source hash
differs from the one the rendition was extracted from, or a malformed or duplicated version ID or path.
"""
from contextlib import closing
import json
from pathlib import Path
import re

from tools import signed_json
from tools.context_index import context_index as index
from tools.substrate import docbank_client, docbank_routing, identity_map
from tools.substrate.errors import NO_SNAPSHOT, SNAPSHOT_REFUSED, RetrieverFailure

FORMAT = 1
LIMIT = 64 * 1024 * 1024
MAX_FENCE = 65536  # one search fence (docbank PR 28); the retriever refuses a larger floor at search time
UNREAD = "docbank-unread"
COVERAGE_CHUNK = 256  # one coverage request carries the version IDs in its URL
UUID4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def location(db):
    return Path(db).with_name(Path(db).name + ".docbank-fence.json")


def _refuse(message):
    return RetrieverFailure(SNAPSHOT_REFUSED, message)


def check(documents, *, nodes_once=True):
    """Refuse ambiguous bindings: a malformed or repeated version ID or path, and (``nodes_once``) a repeated node."""
    versions, nodes, paths = set(), set(), set()
    for item in documents:
        if not isinstance(item.get("version_id"), str) or UUID4.fullmatch(item["version_id"]) is None:
            raise _refuse("A docbank version ID is not a canonical UUIDv4")
        if item["version_id"] in versions or (nodes_once and item["node_id"] in nodes) or item["path"] in paths:
            raise _refuse("Two selected renditions share a docbank version, node or path")
        versions.add(item["version_id"]), nodes.add(item["node_id"]), paths.add(item["path"])


def _receipt_number(receipt_id):
    return int(receipt_id[1:]) if re.fullmatch(r"D\d+", receipt_id) else -1


def _one_per_node(documents):
    """``(documents, uncovered paths)``: docbank accepts one version per node in a fence, so the later receipt of a
    node is fenced and the others are reported uncovered. Every candidate's version ID and path are validated first, so a bad binding is never hidden by a later receipt."""
    check(documents, nodes_once=False)
    seen = {}
    for item in documents:
        held = seen.get(item["node_id"])
        if held is None or _receipt_number(item["receipt_id"]) > _receipt_number(held["receipt_id"]):
            seen[item["node_id"]] = item
    kept = [item for item in documents if seen[item["node_id"]] is item]
    return kept, sorted(item["path"] for item in documents if seen[item["node_id"]] is not item)


def derive(root, connection, vault_uid, coverage=None):
    """The snapshot record of the published index ``connection`` reads. ``coverage`` is the daemon's
    ``format-coverage/v1`` snapshot (None: only images and HTML are local)."""
    published = json.loads(connection.execute("SELECT config FROM published_selection").fetchone()[0])
    renditions = {item["path"]: item for item in published.get("renditions", [])}
    pins = dict(connection.execute("SELECT path,pin FROM document_pins"))
    levels = dict(connection.execute("SELECT path,level FROM document_confidence"))
    hashes = dict(connection.execute("SELECT path,hash FROM documents"))
    payloads = dict(connection.execute("SELECT path,payload FROM rendition_documents"))
    rows = [row for row in identity_map.bindings(root, backend_kind="docbank",
                                                 receipt_ids=[i["receipt_id"] for i in renditions.values()])
            if row["rendition_path"] is None]
    by_artifact = {row["artifact_id"]: row for row in rows}
    documents, local = [], []
    routes = docbank_routing.coverage_index(coverage) if coverage is not None else None
    for path, item in sorted(renditions.items()):
        source = json.loads(payloads[path])["source"]
        backend, kind = docbank_routing.route(source["path"], routes, item.get("format"))
        if backend == docbank_routing.LOCAL:
            local.append({"path": path, "receipt_id": item["receipt_id"], "kind": kind, "level": levels[path]})
            continue
        row = by_artifact.get(source["artifact_id"])
        if row is None or row["receipt_id"] != item["receipt_id"]:
            raise _refuse("A selected rendition has no docbank binding of its original; bind it first")
        if row["source_sha256"] != source["sha256"]:
            raise _refuse("A docbank binding does not hold the bytes the rendition was extracted from")
        documents.append({"path": path, "receipt_id": item["receipt_id"], "artifact_id": row["artifact_id"],
                          "source_sha256": row["source_sha256"], "node_id": int(row["backend_document_id"]),
                          "version_id": row["backend_version_id"], "level": levels[path], "pin": pins[path],
                          "document_hash": hashes[path]})
    documents, uncovered = _one_per_node(documents)
    check(documents)
    metadata = dict(connection.execute("SELECT key,value FROM metadata"))
    return {"format": FORMAT, "vault_uid": vault_uid,
            "generation": {"published_at": metadata["published_at"], "manifest_hash": metadata["manifest_hash"]},
            "documents": documents, "uncovered": uncovered, "local": local}


def publish(root, db, client, profile=None):
    """Derive and atomically write the snapshot for the index at ``db``; returns the record. The previous snapshot
    survives any refusal. ``profile`` is the retrieval profile (default: the instance's configured one)."""
    vault = client.call("GET", "/api/v1/vault").json().get("vault_id")
    if not isinstance(vault, str) or UUID4.fullmatch(vault) is None:
        raise _refuse("docbank did not report a vault identity")
    with closing(index.readonly(Path(db))) as connection:
        record = derive(root, connection, vault, coverage(client))
    if profile is None:
        settings = docbank_client.load_config(root)
        profile = settings.get("retrieval_profile", settings.get("extraction_profile"))
    if profile is not None:
        try:
            previous = load(db)
        except RetrieverFailure:
            previous = None
        _serve_unread_locally(record, client, profile, previous)
    signed_json.write(location(db), record)
    return record


def read_counts(client, vault_uid, profile, ids):
    """``(profile fingerprint, versions docbank has read, versions it withdrew)`` for at most ``COVERAGE_CHUNK``
    version IDs. A withdrawn (trashed) version is ``stale``: docbank no longer serves it and neither may we."""
    report = client.call("GET", "/api/v1/coverage", query=[
        ("profile", profile), ("vault_uid", vault_uid), *[("content_version_id", item) for item in ids]]).json()
    renditions = report["renditions"]
    # A version being read again still serves its previous text, but only ``complete`` proves it: treat it as unread.
    return report["profile_fingerprint"], renditions["complete"], renditions.get("stale", 0)


def _serve_unread_locally(record, client, profile, previous):
    """Move every version docbank has not read from ``documents`` to ``local`` and record the profile. A version
    docbank withdrew (trashed) is dropped from both: it must not be served from the local index either. A version
    the previous snapshot fenced under the same vault and profile stays read: its text is immutable."""
    items = {item["version_id"]: item for item in record["documents"]}
    if not items:
        return
    fingerprint, _, _ = read_counts(client, record["vault_uid"], profile, [next(iter(items))])
    known, refused = set(), set()
    if previous is not None and previous["vault_uid"] == record["vault_uid"] \
            and previous.get("read_by") == {"profile": profile, "fingerprint": fingerprint}:
        known = {item["version_id"] for item in previous["documents"]}
        refused = {item.get("version_id") for item in previous.get("local", []) if item["kind"] == UNREAD}
    unread, withdrawn = set(), set()

    def split(ids):  # coverage counts the versions of each state but does not name them: halve a mixed group
        if not ids:
            return
        found, complete, stale = read_counts(client, record["vault_uid"], profile, ids)
        if found != fingerprint:
            raise _refuse("The docbank retrieval profile changed during publication")
        if complete == len(ids):
            return
        if stale == len(ids):
            withdrawn.update(ids)
            return
        if complete == 0 and stale == 0:
            unread.update(ids)
            return
        middle = len(ids) // 2
        split(ids[:middle]), split(ids[middle:])

    # Versions that were unread last time are asked about together, so a steady state costs a few requests.
    for group in ([i for i in items if i in refused], [i for i in items if i not in refused and i not in known]):
        for start in range(0, len(group), COVERAGE_CHUNK):
            split(group[start:start + COVERAGE_CHUNK])
    record["documents"] = [item for item in record["documents"] if item["version_id"] not in unread | withdrawn]
    record["local"].extend({"path": item["path"], "receipt_id": item["receipt_id"], "kind": UNREAD,
                            "level": item["level"], "version_id": item["version_id"]}
                           for version, item in items.items() if version in unread)
    record["read_by"] = {"profile": profile, "fingerprint": fingerprint}


def coverage(client):
    """The daemon's ``format-coverage/v1`` snapshot, or None when it has no such endpoint (a daemon that cannot say
    what it reads: only images and HTML are then routed to the local index)."""
    response = client.send("GET", "/api/v1/formats/capabilities")
    if response.status == 404:
        return None
    if response.status != 200:
        raise _refuse(f"docbank refused its format coverage (HTTP {response.status})")
    return response.json()


def counts(record):
    """Documents per backend, and the local ones per format: numbers only."""
    kinds = {}
    for item in record.get("local", []):
        kinds[item["kind"]] = kinds.get(item["kind"], 0) + 1
    return {"docbank": len(record["documents"]), "local": len(record.get("local", [])),
            "local_formats": dict(sorted(kinds.items()))}


def load(db):
    """The last valid snapshot beside ``db`` or a coded refusal."""
    try:
        record = signed_json.read(location(db), FORMAT, LIMIT)
    except (OSError, ValueError):
        record = None
    if record is None:
        raise RetrieverFailure(NO_SNAPSHOT, "No valid docbank fence snapshot is published for this index")
    try:
        if UUID4.fullmatch(record["vault_uid"]) is None or not isinstance(record.get("uncovered", []), list):
            raise ValueError
        check(record["documents"])
        local = record.get("local", [])
        paths = [item["path"] for item in [*record["documents"], *local]]
        if not isinstance(local, list) or len(set(paths)) != len(paths) \
                or not all(isinstance(item.get("kind"), str) for item in local):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise _refuse("The published docbank fence snapshot is inconsistent") from None
    return record


def main(argv=None):
    """``python -m tools.substrate.docbank_snapshot --root ROOT publish``: derive and write the snapshot for the
    published index (run after ``build`` or ``standing-publish``); prints the counts, never a document."""
    import argparse
    from tools import policy
    from tools.substrate import registry
    parser = argparse.ArgumentParser(prog="python -m tools.substrate.docbank_snapshot", description=main.__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--db", type=Path)
    parser.add_argument("command", choices=("publish", "status"))
    args = parser.parse_args(argv)
    root = args.root.resolve()
    db = index.validate_db_path(root, args.db or root / policy.validate_instance_roots(root)["context_index_db"])
    try:
        if args.command == "publish":
            record = publish(root, db, registry.document_store("docbank", root=root).client)
        else:
            record = load(db)
    except Exception as error:  # a refusal of any layer is one printed line and exit 1
        print(f"docbank-snapshot: {type(error).__name__}: {error}")
        return 1
    print(json.dumps({"vault_uid": record["vault_uid"], "generation": record["generation"],
                      "documents": len(record["documents"]), "uncovered": len(record.get("uncovered", [])),
                      "backends": counts(record), "uncovered_paths": record.get("uncovered", [])[:20]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
