"""Before/after eval for the Carbon review findings on the docbank backend (Kata 34vb, PR 172).

``python -m tests.docbank_review_eval`` runs one synthetic scenario per finding against a scratch API-only
docbank daemon and reports ``correct`` (true when the backend behaves as the finding requires) for each.
Run it on the commit before the fixes (60e30df, then f5d7435 for the r2_ scenarios) for the before result and on the branch for the after result.
A scenario that raises something other than a clean refusal counts as incorrect. All bytes are synthetic."""
import hashlib
import json
import sys
import tempfile
import threading
from pathlib import Path

from tests import docbank_daemon
from tools.catalog import catalog_store as catalog
from tools.intake import store as ledger, upload
from tools.substrate import docbank_client, identity_map, registry
from tools.substrate.errors import DocumentStoreFailure

ONE, TWO, THREE = b"synthetic one\n", b"synthetic two\n", b"synthetic three\n"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def put(store, key, raw, **extra):
    return store.put(raw, expected_sha256=sha(raw), provenance={"origin_key": key, **extra})


def refused(call):
    try:
        call()
    except DocumentStoreFailure:
        return True
    except Exception:  # noqa: BLE001 - an unclean failure is the defect the eval measures
        return False
    return False


def exact_successor(daemon):
    store = registry.document_store("docbank", url=daemon.url, api_key=daemon.key)
    a, b1 = put(store, "receipt:D1", ONE), put(store, "receipt:D2", TWO)
    store.mark_superseded(a.version_id, b1.version_id)
    put(store, "receipt:D2", THREE)
    try:
        return store.get_version(a.version_id).superseded_by == b1.version_id
    except Exception:  # noqa: BLE001
        return False


def explicit_supersedes(daemon):
    store = registry.document_store("docbank", url=daemon.url, api_key=daemon.key)
    first = put(store, "receipt:D1", ONE)
    echoed = refused(lambda: put(store, "receipt:D1", ONE, supersedes=first.version_id))
    return echoed and len(store.versions(first.document_id)) == 1


def audit_history(daemon):
    store = registry.document_store("docbank", url=daemon.url, api_key=daemon.key)
    first = put(store, "receipt:D1", ONE)
    put(store, "receipt:D1", TWO)
    daemon.blob(first.sha256).write_bytes(b"synthetic damaged bytes\n")
    report = store.audit_integrity()
    return report["mismatches"] == 1 and report["checked"] == 2


def trashed_in_feed(daemon):
    store = registry.document_store("docbank", url=daemon.url, api_key=daemon.key)
    kept, gone = put(store, "receipt:D1", ONE), put(store, "receipt:D2", TWO)
    node = store._node(int(gone.document_id))
    store.client.call("POST", f"/api/v1/nodes/{node['id']}/trash", headers={"If-Match": str(node["revision"])})
    return store.changes(None).changes == (kept.version_id,)


def out_of_root_in_feed(daemon):
    mine = registry.document_store("docbank", url=daemon.url, api_key=daemon.key, vault_root="/librarian")
    other = registry.document_store("docbank", url=daemon.url, api_key=daemon.key, vault_root="/other-root")
    kept = put(mine, "receipt:D1", ONE)
    put(other, "receipt:D3", THREE)
    return mine.changes(None).changes == (kept.version_id,)


def malformed_config(daemon):
    def failure(call):
        try:
            call()
        except DocumentStoreFailure as error:
            return error.code == "backend-config"
        except Exception:  # noqa: BLE001
            return False
        return False
    urls = ("http://127.0.0.1:abc", "http://127.0.0.1:99999", "http://[::1")
    roots = ("librarian", "/a/../b", "/a//b")
    return all(failure(lambda u=u: docbank_client.Client(u, "k")) for u in urls) and all(
        failure(lambda r=r: registry.document_store("docbank", url=daemon.url, api_key=daemon.key, vault_root=r))
        for r in roots)


def _rendition_case(daemon, original_first):
    from tools.extraction import extract
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "instance"
        root.mkdir()
        ledger.initialize(root)
        catalog.initialize(root)
        drop = Path(directory) / "drop"
        drop.mkdir()
        (drop / "a.md").write_bytes(ONE)
        ids = upload.submit(root, drop / "a.md", upload.descriptor(
            submission_id="sub-1", format_name="text", name="a.md", actor="eval-runner", reason="Review eval"))["records"]
        store = registry.document_store("docbank", root=root, url=daemon.url, api_key=daemon.key)
        prepared = extract.run(root, "prepare", ids["receipt_id"], "text")
        extract.run(root, "verify", ids["receipt_id"], "text")
        extract.run(root, "register", ids["receipt_id"], "text", "eval-runner", catalog.status(root)["state_token"])
        child = next(r for r in catalog.read_records(root, receipt=ids["receipt_id"])["records"]
                     if r["kind"] == "artifact" and r["data"]["role"] == "generated-rendition")
        raw = (root / prepared["rendition"]).read_bytes()
        if original_first:
            store.put(ONE, expected_sha256=sha(ONE), provenance={"artifact_id": ids["artifact_id"]})
        clean = refused(lambda: store.put(raw, expected_sha256=sha(raw), provenance={"artifact_id": child["id"]}))
        if not original_first:  # the original must still be put and bound afterwards
            store.put(ONE, expected_sha256=sha(ONE), provenance={"artifact_id": ids["artifact_id"]})
        rows = identity_map.bindings(root, backend_kind="docbank")
        return clean and [r["artifact_id"] for r in rows] == [ids["artifact_id"]] and len(
            store.versions(rows[0]["backend_document_id"])) == 1


def rendition_collision(daemon):
    first = _rendition_case(daemon, True)
    other = docbank_daemon.Daemon()
    try:
        return first and _rendition_case(other, False)
    finally:
        other.stop()


def _failure_code(call):
    try:
        call()
    except DocumentStoreFailure as error:
        return error.code
    except Exception:  # noqa: BLE001
        return "unclean"
    return None


def trashed_is_unknown(daemon):
    store = registry.document_store("docbank", url=daemon.url, api_key=daemon.key)
    kept, gone = put(store, "receipt:D1", ONE), put(store, "receipt:D2", TWO)
    node = store._node(int(gone.document_id))
    store.client.call("POST", f"/api/v1/nodes/{node['id']}/trash", headers={"If-Match": str(node["revision"])})
    calls = (lambda: store.get_version(gone.version_id), lambda: store.read(gone.version_id),
             lambda: store.verify_integrity(gone.version_id), lambda: store.versions(gone.document_id),
             lambda: store.mark_superseded(kept.version_id, gone.version_id))
    return all(_failure_code(call) in ("unknown-version", "unknown-document") for call in calls)


def link_stays_pinned(daemon):
    store = registry.document_store("docbank", url=daemon.url, api_key=daemon.key)
    a1, b1 = put(store, "receipt:D1", ONE), put(store, "receipt:D2", TWO)
    store.mark_superseded(a1.version_id, b1.version_id)
    a2 = put(store, "receipt:D1", THREE)
    put(store, "receipt:D2", b"synthetic four\n")
    chain = store.versions(a1.document_id)
    return [v.superseded_by for v in chain] == [b1.version_id, None] and chain[1].version_id == a2.version_id and \
        _failure_code(lambda: store.mark_superseded(a2.version_id, b1.version_id)) == "supersession-refused"


def _race(daemon, key, puts):
    """Put ``[(bytes, collector receipt)]`` at once through separate clients; the versions (None on failure)."""
    stores = [registry.document_store("docbank", url=daemon.url, api_key=daemon.key) for _ in puts]
    results, gate = [None] * len(puts), threading.Barrier(len(puts))

    def work(index, raw, receipt):
        try:
            gate.wait()
            results[index] = put(stores[index], key, raw, collector_receipt_id=receipt)
        except Exception:  # noqa: BLE001 - a failed put is a None result
            pass
    threads = [threading.Thread(target=work, args=(i, raw, receipt)) for i, (raw, receipt) in enumerate(puts)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    return stores[0], results


def concurrent_first_puts(daemon):
    from tools.substrate.docbank_document_store import node_dir
    ok = True
    for same, letter in ((True, "a"), (False, "b")):
        key = "collector:" + letter * 24
        store, results = _race(daemon, key, [(ONE, "rcpt-" + letter * 24),
                                             (ONE if same else TWO, "rcpt-" + ("c" if same else "d") * 24)])
        if None in results or results[0].document_id != results[1].document_id \
                or results[0].version_id == results[1].version_id:
            ok = False
            continue
        directory = store.client.call("GET", "/api/v1/path", query={"path": node_dir(store.vault_root, key)}).json()["id"]
        ok = ok and [c["name"] for c in store._get(f"/api/v1/nodes/{directory}/children", "x")["items"]] == ["document"]
    return ok


def identity_checked_before_write(daemon):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "instance"
        root.mkdir()
        ledger.initialize(root)
        catalog.initialize(root)
        drop = Path(directory) / "drop"
        drop.mkdir()
        (drop / "a.md").write_bytes(ONE)
        ids = upload.submit(root, drop / "a.md", upload.descriptor(
            submission_id="sub-1", format_name="text", name="a.md", actor="eval-runner", reason="Review eval"))["records"]
        store = registry.document_store("docbank", root=root, url=daemon.url, api_key=daemon.key)
        wrong = ({"receipt_id": "D99"}, {"origin_key": "receipt:D99"}, {"upstream_key": "not-hex"},
                 {"upstream_key": "0f" * 12, "origin_key": "collector:" + "1e" * 12})
        refused_all = all(_failure_code(lambda e=e: store.put(ONE, expected_sha256=sha(ONE), provenance={
            "artifact_id": ids["artifact_id"], **e})) == "invalid-provenance" for e in wrong)
        return refused_all and store.changes(None).changes == ()


def empty_cursor_and_config(daemon):
    store = registry.document_store("docbank", url=daemon.url, api_key=daemon.key)
    put(store, "receipt:D1", ONE)
    cursor_ok = _failure_code(lambda: store.changes("")) == "cursor-expired"
    config_ok = all(_failure_code(lambda o=o: registry.document_store("docbank", **{
        "url": daemon.url, "api_key": daemon.key, **o})) == "backend-config"
        for o in ({"url": ""}, {"api_key": ""}, {"api_key_file": ""}))
    return cursor_ok and config_ok


SCENARIOS = {
    "1_successor_keeps_the_exact_version": exact_successor,
    "2_rendition_cannot_collide_with_its_original": rendition_collision,
    "3_explicit_supersedes_refuses_self": explicit_supersedes,
    "4_audit_reports_damaged_history": audit_history,
    "5_trashed_node_not_in_feed": trashed_in_feed,
    "5_out_of_root_node_not_in_feed": out_of_root_in_feed,
    "6_malformed_config_is_typed": malformed_config,
    "r2_1_trashed_document_is_unknown_to_every_method": trashed_is_unknown,
    "r2_2_link_stays_pinned_to_both_versions": link_stays_pinned,
    "r2_3_concurrent_first_puts_make_one_node": concurrent_first_puts,
    "r2_4_identity_checked_before_any_write": identity_checked_before_write,
    "r2_5_empty_cursor_and_explicit_config": empty_cursor_and_config,
}


def report():
    result = {}
    for name, scenario in SCENARIOS.items():
        daemon = docbank_daemon.Daemon()
        try:
            result[name] = {"correct": bool(scenario(daemon))}
        except Exception as error:  # noqa: BLE001
            result[name] = {"correct": False, "error": type(error).__name__}
        finally:
            daemon.stop()
    result["correct"] = sum(v["correct"] for v in result.values())
    result["scenarios"] = len(SCENARIOS)
    return result


if __name__ == "__main__":
    if not docbank_daemon.binary():
        sys.exit(docbank_daemon.SKIP)
    json.dump(report(), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
