"""Before/after eval for the substrate identity map (Kata 0ga7): binding the local backend changes no result.

``python -m tests.identity_map_eval`` prints a body-free report for a synthetic local-backed instance:
catalog state token and record ids, upload receipts, an index search envelope hash, the integrity audit and
a version-pin answer. ``base`` is taken before any binding (``--base`` runs on the commit before the map) and ``bound`` after every original is bound to the ``local`` store and rebound; the two must be equal,
and and its base equal to the committed golden (``tests/identity_map_eval_golden.json``, ``--base`` output recorded on base commit 61257a4).
The documents are synthetic text written here; no instance data is read or stored.
"""
import hashlib
import json
import sys

from tests.support import WorkspaceCase
from tools.catalog import catalog_store as catalog
from tools.context_index import context_index as index
from tools.context_index import integrity
from tools.intake import store as ledger, upload

TEXTS = {"alpha": b"# Plan\n\nSynthetic alpha text.\n\n## Detail\n\nSynthetic detail text.\n",
         "beta": b"# Notes\n\nSynthetic beta text.\n"}


class Instance(WorkspaceCase):
    def runTest(self):  # a WorkspaceCase is only a fixture here
        pass

    def setUp(self):
        super().setUp()
        ledger.initialize(self.root)
        catalog.initialize(self.root)
        outside = self.root / "outside-inbox"
        outside.mkdir()
        self.ids = []
        for name, raw in TEXTS.items():
            path = outside / (name + ".md")
            path.write_bytes(raw)
            value = upload.descriptor(submission_id="sub-" + name, format_name="text", name=name + ".md",
                                      actor="eval-runner", reason="Identity map eval")
            self.ids.append(upload.submit(self.root, path, value)["records"])
        (self.root / "documents").mkdir()
        for name, raw in TEXTS.items():
            (self.root / "documents" / (name + ".md")).write_bytes(raw)
        self.config["documents"] = [{"path": f"documents/{name}.md", "role": "toolkit-documentation",
                                     "context": []} for name in TEXTS]
        self.build()


def facts(case):
    records = catalog.read_records(case.root)
    audit = integrity.audit(case.root)
    from contextlib import closing
    with closing(index.readonly(case.db)) as db:
        search = json.dumps(index.search(db, "synthetic", 10, None, root=case.root), sort_keys=True)
    state = records["state"]
    return {"revision": state["revision"], "records": state["records"], "record_ids": sorted(r["id"] for r in records["records"]),
            "receipts": [i["receipt_id"] for i in case.ids], "audit_clean": audit["clean"],
            "audit_mismatches": len(audit["items"]), "search_sha256": hashlib.sha256(search.encode()).hexdigest()}


def report():
    case = Instance()
    case.setUp()
    try:
        base = facts(case)
        from tools.substrate import identity_map, registry
        local = registry.document_store("local", root=case.root)
        for ids in case.ids:
            identity_map.bind(case.root, local, ids["artifact_id"], local.get_version(ids["artifact_id"]))
        rows = identity_map.bindings(case.root)
        found = [{"backend_document_id": r["backend_document_id"], "backend_version_id": r["backend_version_id"],
                  "backend_blob_sha256": r["backend_blob_sha256"], "source_sha256": r["source_sha256"],
                  "origin_key": r["origin_key"], "rendition_sha256": r["rendition_sha256"]} for r in rows]
        rebound = identity_map.rebind(case.root, local, found)
        bound = facts(case)
        verified = all(identity_map.read_verified(case.root, local, r["backend_version_id"]) for r in rows)
        stores = integrity.audit(case.root, stores=[local])
        return {"base": base, "bound": bound, "unchanged": base == bound, "bindings": len(rows),
                "rebind_changed": rebound["rebound"], "reads_verified": verified,
                "store_audit_clean": stores["clean"], "store_audit_checked_more": stores["checked"] > 0}
    finally:
        case.doCleanups()


def base_report():
    """The part that needs no identity map: runs on the commit before it."""
    case = Instance()
    case.setUp()
    try:
        return facts(case)
    finally:
        case.doCleanups()


if __name__ == "__main__":
    json.dump(base_report() if "--base" in sys.argv else report(), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
