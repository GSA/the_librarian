"""Before/after eval for the docbank DocumentStore backend (Kata 34vb).

``python -m tests.docbank_backend_eval`` ingests one synthetic Collector drop (several origins, re-collected
versions, identical bytes from two origins) into a fresh catalog, then retains and binds every version through
each backend: ``local`` and, when the registry has it and ``DOCBANK_BIN`` names a binary, ``docbank`` against a
scratch API-only daemon. Per backend it reports the versions bound with a hash equal to the catalog pin
(must be 100%), mismatches (must be 0), the receipts recoverable from the bank alone, and ingest throughput.
On the PR base commit ``docbank`` is not a registered backend, so it reports ``available: false`` (before).
All documents are synthetic text written here; no instance data is read."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time

from tools.catalog import catalog_store as catalog
from tools.intake import store as ledger, upload
from tools.substrate import identity_map, registry

# origin -> the successive byte contents the Collector delivers for it (re-collected versions)
ORIGINS = {"a" * 24: [b"synthetic page one\n", b"synthetic page one, edited\n", b"synthetic page one, edited again\n"],
           "b" * 24: [b"synthetic shared bytes\n"], "c" * 24: [b"synthetic shared bytes\n"],
           "d" * 24: [b"synthetic table\n", b"synthetic table, revised\n"]}


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def drop(root, outside):
    """Submit the synthetic drop; returns ``[(origin, receipt number, ids, bytes)]`` in delivery order."""
    delivered, number = [], 0
    for origin, versions in ORIGINS.items():
        previous = None
        for index, raw in enumerate(versions):
            number += 1
            sid = f"col-{origin[:4]}-{index}"
            path = outside / (sid + ".txt")
            path.write_bytes(raw)
            value = upload.descriptor(submission_id=sid, format_name="text", name=sid + ".txt", actor="eval-runner",
                                      reason="Docbank backend eval", correction_of=previous)
            ids = upload.submit(root, path, value)["records"]
            delivered.append((origin, "rcpt-" + f"{number:024x}", ids, raw))
            previous = sid
    return delivered


def run(backend, root, delivered, bank):
    started, bound, matching = time.perf_counter(), 0, 0
    handles = {}  # artifact id -> the backend handle its binding holds
    for origin, receipt, ids, raw in delivered:
        if backend == "local":
            version = bank.get_version(ids["artifact_id"])
            row = identity_map.bind(root, bank, ids["artifact_id"], version, upstream_key=origin,
                                    collector_receipt_id=receipt)
        else:
            bank.put(raw, expected_sha256=sha(raw), provenance={
                "artifact_id": ids["artifact_id"], "upstream_key": origin, "collector_receipt_id": receipt,
                "origin_locator": "origin://example/" + origin[:4], "name": "x.txt"})
            row = next(r for r in identity_map.bindings(root, backend_kind=backend)
                       if r["artifact_id"] == ids["artifact_id"])
        handles[ids["artifact_id"]] = row["backend_version_id"]
        bound += 1
        matching += row["backend_blob_sha256"] == sha(raw) == row["source_sha256"]
    elapsed = time.perf_counter() - started
    # Supersession: every re-collected version must be superseded by the next one of its origin, and the
    # newest of each origin by nothing, as the catalog's correction chain says.
    chains = {}
    for origin, _, ids, _ in delivered:
        chains.setdefault(origin, []).append(handles[ids["artifact_id"]])
    expected = {handle: (chain[index + 1] if index + 1 < len(chain) else None)
                for chain in chains.values() for index, handle in enumerate(chain)}
    correct = sum(bank.get_version(handle).superseded_by == successor for handle, successor in expected.items())
    report = {"available": True, "versions": len(delivered), "bound": bound, "bound_matching_hash": matching,
              "percent_bound_matching": round(100 * matching / len(delivered), 1), "mismatches": bound - matching,
              "supersession_checked": len(expected), "supersession_correct": correct,
              "percent_supersession_correct": round(100 * correct / len(expected), 1),
              "versions_per_second": round(len(delivered) / elapsed, 1)}
    if backend == "docbank":
        from tools.substrate.docbank_document_store import COLLECTOR_KIND
        recovered = sum(len(bank.receipt_versions(COLLECTOR_KIND, receipt)) == 1 for _, receipt, _, _ in delivered)
        report["receipts_recoverable_from_bank"] = recovered
        report["percent_receipts_recoverable"] = round(100 * recovered / len(delivered), 1)
        report["supersession_chain_kept"] = len(bank.versions(next(
            r for r in identity_map.bindings(root, backend_kind=backend))["backend_document_id"])) == 3
    return report


def instance():
    directory = tempfile.TemporaryDirectory()
    root = Path(directory.name) / "instance"
    root.mkdir()
    ledger.initialize(root)
    catalog.initialize(root)
    outside = Path(directory.name) / "drop"
    outside.mkdir()
    return directory, root, outside


def report():
    result = {}
    for backend in ("local", "docbank"):
        directory, root, outside = instance()
        daemon = None
        try:
            delivered = drop(root, outside)
            if backend == "local":
                from tools.substrate.local_document_store import LocalDocumentStore
                bank = LocalDocumentStore(root)
            elif "docbank" not in registry.BACKENDS["document_store"]:
                result[backend] = {"available": False, "reason": "no docbank backend is registered"}
                continue
            else:
                from tests import docbank_daemon
                if not docbank_daemon.binary():
                    result[backend] = {"available": False, "reason": docbank_daemon.SKIP}
                    continue
                daemon = docbank_daemon.Daemon()
                bank = registry.document_store("docbank", root=root, url=daemon.url, api_key=daemon.key)
            result[backend] = run(backend, root, delivered, bank)
        finally:
            if daemon is not None:
                daemon.stop()
            directory.cleanup()
    return result


if __name__ == "__main__":
    json.dump(report(), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
