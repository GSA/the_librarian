"""Before/after eval for the split backup (Kata r40f): vault in docbank, Librarian stores local.

``python -m tests.docbank_backup_eval`` builds one synthetic instance whose originals are also held by a scratch
docbank daemon (loopback, private temporary vault), then reports:

* ``local_everything``: the existing local instance backup, which archives every original (the only mode on the PR
  base commit, where the ``docbank`` Backup backend does not exist);
* ``split``: the vault snapshot by docbank plus the Librarian-only archive (size, time, originals left out);
* ``drill``: back up both, wipe both, restore both, then check every identity-map row: bound blob hash equal to
  the catalog pin, read back verified from the restored vault, and the integrity audit clean.

Every byte is generated here from a counter; no instance or vault data is read. Every directory is created under a
unique temporary directory and removed, and the scratch daemon is stopped, before the report is printed."""
import base64
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tarfile
import tempfile
import time

from tools import instance_backup
from tools.catalog import catalog_store as catalog
from tools.context_index import integrity
from tools.intake import store as ledger, upload
from tools.substrate import identity_map, registry

FILES, SIZE = 6, 256 * 1024  # six text originals of 256 KiB


def synthetic(index, size=SIZE):
    """Deterministic text for original ``index``: base64 of a hash chain, so it compresses to about three quarters
    (a hash chain, not any real content)."""
    blocks, seed = [], f"synthetic-original-{index}".encode()
    for _ in range(size * 3 // 4 // 32 + 1):
        seed = hashlib.sha256(seed).digest()
        blocks.append(seed)
    return base64.b64encode(b"".join(blocks))[:size - 1] + b"\n"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def populate(root, outside, bank, count=FILES):
    """Submit ``count`` synthetic originals (the last one a correction of the first) and bind each to ``bank``."""
    originals = []
    for index in range(count):
        raw = synthetic(index)
        sid = f"split-{index}"
        path = outside / (sid + ".txt")
        path.write_bytes(raw)
        value = upload.descriptor(submission_id=sid, format_name="text", name=sid + ".txt", actor="eval-runner",
                                  reason="Split backup eval", correction_of="split-0" if index == count - 1 else None)
        ids = upload.submit(root, path, value)["records"]
        bank.put(raw, expected_sha256=sha(raw), provenance={
            "artifact_id": ids["artifact_id"], "upstream_key": f"{index:024x}", "name": sid + ".txt",
            "collector_receipt_id": f"rcpt-{index:024x}", "origin_locator": f"origin://example/{index}"})
        originals.append((ids["artifact_id"], raw))
    return originals


def build(directory):
    """``(root, outside)``: a fresh instance and a drop folder outside it, below ``directory``."""
    root = Path(directory) / "instance"
    root.mkdir(parents=True)
    ledger.initialize(root)
    catalog.initialize(root)
    outside = Path(directory) / "drop"
    outside.mkdir()
    return root, outside


def tar_bytes(prefix):
    return Path(str(prefix) + ".tar.gz").stat().st_size


def repository_bytes(repo):
    return sum(path.stat().st_size for path in Path(repo).rglob("*") if path.is_file())


def restore_stores(prefix, destination):
    """Extract the Librarian part of a backup into ``destination`` (the runbook's ``tar -xzf``)."""
    with tarfile.open(str(prefix) + ".tar.gz", "r:gz") as tar:
        members = [m for m in tar.getmembers() if not m.name.startswith(instance_backup.META)]
        tar.extractall(destination, members=members, filter="tar")


def drill(scratch, daemon_class):
    """Back up both parts, wipe both, restore both and check every identity-map row. Returns the report."""
    root, outside = build(scratch / "source")
    repo = scratch / "repo"
    first = daemon_class()
    try:
        bank = registry.document_store("docbank", root=root, url=first.url, api_key=first.key)
        originals = populate(root, outside, bank)
        rows_before = identity_map.bindings(root, backend_kind="docbank")
        backend = registry.backup("docbank", root=root, url=first.url, api_key=first.key, repo=str(repo))
        prefix = scratch / "out" / "split"
        prefix.parent.mkdir()
        manifest = backend.create(root, prefix)
        verified = backend.verify(prefix)
    finally:
        first.stop()  # wipe the vault: its directory goes with the daemon
    shutil.rmtree(scratch / "source")  # wipe the instance
    recovery = daemon_class()
    target = scratch / "restored-vault"
    try:
        recoverer = registry.backup("docbank", url=recovery.url, api_key=recovery.key, repo=str(repo))
        restored_vault = recoverer.restore_vault(prefix, target)
    finally:
        recovery.stop()
    kit = scratch / "restored-instance"
    kit.mkdir()
    restore_stores(prefix, kit)
    ledger.relocate(kit)  # the runbook's rebinding of the intake ledger to its new host path
    second = daemon_class(home=target)
    try:
        bank = registry.document_store("docbank", root=kit, url=second.url, api_key=second.key)
        rows = identity_map.bindings(kit, backend_kind="docbank")
        expected = {artifact: sha(raw) for artifact, raw in originals}
        pins = {row["artifact_id"]: identity_map.pin_of(kit, row["artifact_id"])["blob_sha256"] for row in rows}
        verifying = 0
        for row in rows:
            raw = identity_map.read_verified(kit, bank, row["backend_version_id"])
            verifying += (sha(raw) == pins[row["artifact_id"]] == expected[row["artifact_id"]]
                          == row["backend_blob_sha256"])
        audit = integrity.audit(kit, stores=[bank])
        return {"rows_before": len(rows_before), "rows_restored": len(rows), "rows_verified": verifying,
                "percent_rows_verified": round(100 * verifying / len(rows_before), 1),
                "same_handles": sorted(r["backend_version_id"] for r in rows)
                == sorted(r["backend_version_id"] for r in rows_before),
                "integrity_clean": audit["clean"], "integrity_checked": audit["checked"],
                "vault_proof": restored_vault["proof"], "verify_ok": verified["ok"],
                "originals_left_out": manifest["excluded"]["vault_files"]}
    finally:
        second.stop()


def sizes(scratch, daemon_class):
    """Local-everything versus split backup of one synthetic instance: bytes and seconds."""
    root, outside = build(scratch / "sizes")
    daemon = daemon_class()
    try:
        bank = registry.document_store("docbank", root=root, url=daemon.url, api_key=daemon.key)
        populate(root, outside, bank)
        (scratch / "out2").mkdir()
        started = time.perf_counter()
        everything = registry.backup("local").create(root, scratch / "out2" / "local")
        local_seconds = time.perf_counter() - started
        repo = scratch / "repo2"
        backend = registry.backup("docbank", root=root, url=daemon.url, api_key=daemon.key, repo=str(repo))
        started = time.perf_counter()
        manifest = backend.create(root, scratch / "out2" / "split")
        split_seconds = time.perf_counter() - started
        local = tar_bytes(scratch / "out2" / "local")
        part = tar_bytes(scratch / "out2" / "split")
        return {"originals": FILES, "original_bytes": FILES * SIZE,
                "local_everything": {"archive_bytes": local, "seconds": round(local_seconds, 2),
                                     "originals_in_archive": everything["sections"]["sources"]["files"]},
                "split": {"librarian_archive_bytes": part, "vault_repository_bytes": repository_bytes(repo),
                          "seconds": round(split_seconds, 2),
                          "originals_left_out": manifest["excluded"]["vault_files"],
                          "librarian_archive_percent_of_local": round(100 * part / local, 1)}}
    finally:
        daemon.stop()


def report():
    from tests import docbank_daemon
    if "docbank" not in registry.BACKENDS.get("backup", ()):
        return {"available": False, "reason": "no docbank Backup backend is registered",
                "local_everything": local_only()}
    if not docbank_daemon.binary():
        return {"available": False, "reason": docbank_daemon.SKIP, "local_everything": local_only()}
    with tempfile.TemporaryDirectory(prefix="librarian-split-eval-") as directory:
        scratch = Path(directory)
        found = {"available": True}
        found.update(sizes(scratch, docbank_daemon.Daemon))
        found["drill"] = drill(scratch, docbank_daemon.Daemon)
        return found


def local_only():
    """What exists before the split: the local backup of everything (no vault, so the originals are in the archive)."""
    with tempfile.TemporaryDirectory(prefix="librarian-split-eval-") as directory:
        scratch = Path(directory)
        root, outside = build(scratch)
        for index in range(FILES):
            raw = synthetic(index)
            path = outside / f"split-{index}.txt"
            path.write_bytes(raw)
            upload.submit(root, path, upload.descriptor(
                submission_id=f"split-{index}", format_name="text", name=path.name, actor="eval-runner",
                reason="Split backup eval", correction_of="split-0" if index == FILES - 1 else None))
        (scratch / "out").mkdir()
        started = time.perf_counter()
        manifest = registry.backup("local").create(root, scratch / "out" / "local")
        seconds = time.perf_counter() - started
        return {"originals": FILES, "original_bytes": FILES * SIZE, "archive_bytes": tar_bytes(scratch / "out" / "local"),
                "seconds": round(seconds, 2), "originals_in_archive": manifest["sections"]["sources"]["files"]}


if __name__ == "__main__":
    json.dump(report(), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
