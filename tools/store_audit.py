#!/usr/bin/env python3
"""Scheduled full verification of the authority stores; reports every store that fails, changes nothing.

Reads trust the persisted validation receipts and never replay the whole history (Kata 91h5), so
this is the one routine that does: the catalog, the review events, the claim corrections, the agent
learnings, the answer cards and the document validity declarations (when those stores exist) and the intake ledger are each replayed in full, and the newest verified
backup of each store but the ledger is checked against its receipt. A refusal is reported, not raised, so one
damaged store never hides another.
The only writes are the receipts that record the new baseline after a store passes, and a store
that fails loses its review-event receipt so no later reader trusts it.

Exit status 0 when every store verified, 1 when any was flagged, 2 for a usage error. Output is one
body-free JSON object. Run it on a schedule while no intake run holds the catalog, for example::

    17 3 * * *  cd /path/to/instance && .venv/bin/python -m tools.store_audit --root . >> .local/store-audit.log 2>&1
"""
import argparse
from datetime import datetime, timezone
from functools import partial
import json
from pathlib import Path
import sqlite3
import sys
import time

from tools import backups as snapshots, stores as registry


def _run(name, check):
    started = time.perf_counter()
    entry = {"store": name}
    try:
        entry.update(check())
        entry["ok"] = True
    except Exception as error:  # a store is flagged whatever the way it failed; the others still run
        entry["ok"] = False
        # The stores' own refusals are body-free by design; anything else is named by type only.
        entry["error"] = str(error) if type(error).__module__.startswith("tools.") else type(error).__name__
        entry["error_type"] = type(error).__name__
    entry["seconds"] = round(time.perf_counter() - started, 1)
    return entry


def _newest(backups, verify):
    """Verify the newest snapshot of a store whose backups are in ``backups``; None when there is none."""
    entries = [e for e in snapshots.scan(backups) if e.snapshot is not None]
    if not entries:
        return {"backup": None}
    newest = entries[-1]
    state = verify(newest.snapshot)
    return {"backup": {"snapshot": Path(newest.snapshot).name, "revision": state["revision"]}}


def _check(store, root, backups):
    """The check of one authority store: replay it (the stores' reads trust receipts unless ``audit``), then verify its newest backup."""
    module = store.load()
    state = module.status(root, audit=True) if store.audited else module.status(root)
    result = {"revision": state["revision"], store.count: state[store.count], "state_token": state["state_token"]}
    if backups:
        result.update(_newest(module.locations(root)[2], store.verify(root)))
    return result


def audit(root, *, backups=True):
    """The report for the instance at ``root``: one entry per store, ``ok`` only if all verified."""
    from tools.intake import store as ledger

    def ledger_check():
        result = ledger.audit(root)
        return {"requests": result["requests"]}

    def present(exists):
        try:
            return exists()
        except Exception:
            return True  # an unusable location is itself a failure to report, not a store to skip

    reports = []
    for store in registry.AUTHORITY:
        if not store.optional or present(partial(store.exists, root)):
            reports.append(_run(store.name, partial(_check, store, root, backups)))
    if present(lambda: ledger.locations(root)[2].exists()):
        reports.append(_run("intake-ledger", ledger_check))
    return {"command": "store-audit", "finished_at": datetime.now(timezone.utc).isoformat(),
            "ok": all(entry["ok"] for entry in reports), "stores": reports,
            "boundary": "Integrity audit of recorded hashes and contracts; not source verification, "
                        "and not a check of files under the instance's data roots."}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--no-backups", action="store_true", help="Skip verifying the newest backup of each store")
    args = parser.parse_args(argv)
    try:
        report = audit(args.root, backups=not args.no_backups)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
        print("store-audit: " + type(error).__name__, file=sys.stderr)
        return 2
    sys.stdout.write(json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
