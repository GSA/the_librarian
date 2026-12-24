#!/usr/bin/env python3
"""Synthetic publication benchmark: 0, 1 and 100 changed selections against a published index (Kata e284).

For each size it builds one synthetic instance (``publish_benchmark.build``), publishes it once with each
measured tree, and then, for every arm, delta and sample, restores the published state of the mutable parts
only (the index and its memos, the intake ledger and the selection manifest; retained extractions,
originals and the catalog and review stores are never copied, so their inodes and ctimes stay what a
real instance keeps between publications) and applies the
delta to the selection manifest (half new selections, half removed ones, so ``K`` changes means about
``K/2`` of each; a changed document is a new receipt and rendition in this product) and times one
``cohort.publish`` in a fresh process, through to a fresh reader finding the new text.

Arms: ``incremental`` (this tree), ``clean`` (this tree, ``LIBRARIAN_FULL_BUILD=1``: the clean build
the new code keeps for fallback) and, with ``--baseline-tree``, ``baseline`` (a checkout of the current
main, whose publication always rebuilds the index). Each reports wall seconds, the publication mode and
fallback the engine recorded, documents verified in full, retained-extraction opens, bytes read/written
by the publishing process (``/proc/self/io``) and the index file's size change.

State: ``warm`` leaves the instance as ``cp`` wrote it (page cache warm); ``cold`` first asks the kernel
to drop the instance's cached pages (``posix_fadvise``; best effort without root). The process is always
new, so interpreter and per-process proof caches are cold; ``republish_s`` is the same process publishing
again unchanged (warm process).

Bounded and observable: ``--deadline`` caps the whole run (a measurement that would not finish by then is
skipped and recorded), each child has a timeout, every result is one JSON line on stdout and in
``--log``, progress lines go to stderr, and the exit status is 0 (complete), 2 (deadline skipped work) or 1
(a measurement failed). Synthetic fixtures only; never point it at a real instance.

    python3 tools/diagnostics/incremental_publish_benchmark.py --sizes 1000,3000 --samples 5 \\
        --baseline-tree ../main-checkout --deadline 1800 --log bench.jsonl
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

DEFAULT_DB = "tools/context_index/.local/index.sqlite3"
ARMS = ("incremental", "clean", "baseline")

CHILD = r"""
import json, os, sys, time
tree, root, policy_path, manifest, mode, probe = sys.argv[1:7]
sys.path.insert(0, tree); os.chdir(tree)
from pathlib import Path
from tools.context_index import context_index as index, renditions
from tools.intake import cohort
root = Path(root)
opens = [0]
def audit(event, args):
    if event == "open" and isinstance(args[0], str) and args[0].endswith("/extraction.json"):
        opens[0] += 1
sys.addaudithook(audit)
checked, evidence = [0], []
real_check, real_build = renditions._check_selection, index.build
def counted(work, item):
    checked[0] += 1
    return real_check(work, item)
def recorded(*a, **k):
    out = real_build(*a, **k)
    evidence.append(out.get("publication", {"mode": "clean", "fallback": "baseline build (always clean)"}))
    return out
renditions._check_selection, index.build = counted, recorded
def io():
    values = {}
    for line in Path("/proc/self/io").read_text().splitlines():
        key, _, value = line.partition(": ")
        values[key] = int(value)
    return values
db = root / "tools/context_index/.local/index.sqlite3"
size = db.stat().st_size if db.exists() else 0
before = io()
start = time.perf_counter()
report = cohort.publish(root, policy_path=policy_path, manifest=manifest)
publish_s = time.perf_counter() - start
after = io()
from contextlib import closing
found = None
with closing(index.readonly(db)) as c:
    documents = c.execute("SELECT count(*) FROM rendition_documents").fetchone()[0]
    if probe:
        found = c.execute("SELECT count(*) FROM search_fts WHERE search_fts MATCH ?", ('"' + probe + '"',)).fetchone()[0]
visible_s = time.perf_counter() - start
out = {"publish_s": round(publish_s, 3), "visible_s": round(visible_s, 3),
       "published": report["counts"]["published"], "available": report["publication"]["available"],
       "documents": documents, "probe_hits": found, "verified_in_full": checked[0], "extraction_opens": opens[0],
       "publication": evidence[-1] if evidence else {"mode": "unchanged", "fallback": None},
       "read_mb": round((after["rchar"] - before["rchar"]) / 1e6, 1),
       "written_mb": round((after["wchar"] - before["wchar"]) / 1e6, 1),
       "index_delta_mb": round((db.stat().st_size - size) / 1e6, 1)}
if mode == "twice":
    start = time.perf_counter()
    cohort.publish(root, policy_path=policy_path, manifest=manifest)
    out["republish_s"] = round(time.perf_counter() - start, 3)
print(json.dumps(out))
"""


class Run:
    """Bookkeeping shared by every measurement: deadline, log file, progress."""

    def __init__(self, deadline, log):
        self.end, self.log, self.skipped, self.failed = time.monotonic() + deadline, log, 0, 0
        self.expected = {}  # arm-size key -> longest observed seconds

    def left(self):
        return self.end - time.monotonic()

    def emit(self, row):
        line = json.dumps(row, sort_keys=True)
        print(line, flush=True)
        if self.log:
            with open(self.log, "a") as stream:
                stream.write(line + "\n")

    def progress(self, message):
        print(f"[{time.strftime('%H:%M:%S')} +{int(self.end - time.monotonic())}s left] {message}",
              file=sys.stderr, flush=True)


def drop_cache(root):
    """Ask the kernel to forget the instance's cached file pages (clean pages only)."""
    for directory, _, names in os.walk(root):
        for name in names:
            try:
                descriptor = os.open(os.path.join(directory, name), os.O_RDONLY)
            except OSError:
                continue
            try:
                os.posix_fadvise(descriptor, 0, 0, os.POSIX_FADV_DONTNEED)
            finally:
                os.close(descriptor)


MUTABLE = ("tools/context_index/.local", ".local/intake", "config")  # what a publication writes


def save(instance, destination):
    shutil.rmtree(destination, ignore_errors=True)
    for name in MUTABLE:
        if (instance / name).exists():
            shutil.copytree(instance / name, destination / name, symlinks=True)
    return destination


def restore(instance, source):
    """Put the mutable parts back as ``save`` kept them; nothing a publication only reads is touched."""
    for name in MUTABLE:
        shutil.rmtree(instance / name, ignore_errors=True)
        if (source / name).exists():
            shutil.copytree(source / name, instance / name, symlinks=True)


def spawn(tree, root, mode, probe, manifest, policy_path, timeout, environment=None):
    done = subprocess.run([sys.executable, "-c", CHILD, str(tree), str(root), policy_path, manifest, mode, probe],
                          capture_output=True, text=True, timeout=max(1, timeout),
                          env={**os.environ, **(environment or {})})
    if done.returncode:
        raise RuntimeError(done.stderr[-1500:])
    return json.loads(done.stdout.strip().splitlines()[-1])


def write_selection(root, full, count, delta, manifest):
    """Select the first ``count`` renditions, then apply ``delta`` changes: half removed from the front,
    half new ones taken from the held-back tail. Returns the text probe of one new selection (or "")."""
    removed, added = delta // 2, delta - delta // 2
    chosen = full["renditions"][removed:count] + full["renditions"][count:count + added]
    path = Path(root) / manifest
    path.write_text(json.dumps(dict(full, renditions=chosen), indent=2, sort_keys=True) + "\n")
    return f"synthetic line {count + added}" if added else ""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tree", type=Path, default=Path(__file__).resolve().parents[2], help="checkout measured as incremental/clean")
    parser.add_argument("--baseline-tree", type=Path, help="checkout of current main, measured as baseline")
    parser.add_argument("--sizes", default="1000")
    parser.add_argument("--deltas", default="0,1,100")
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--states", default="warm", help="comma list of warm,cold")
    parser.add_argument("--lines", type=int, default=0, help="filler lines (about 70 bytes) per document")
    parser.add_argument("--arms", default="incremental,clean,baseline")
    parser.add_argument("--deadline", type=int, default=1800, help="seconds for the whole run")
    parser.add_argument("--child-timeout", type=int, default=900)
    parser.add_argument("--log", type=Path, help="append one JSON line per result here")
    parser.add_argument("--keep", action="store_true", help="keep the scratch instance directories")
    args = parser.parse_args(argv)
    tree = args.tree.resolve()
    from _harness import use_tree
    use_tree(Path(__file__).resolve().parents[2])
    from tools.diagnostics import publish_benchmark as bench
    arms = [arm for arm in args.arms.split(",") if arm and (arm != "baseline" or args.baseline_tree)]
    trees = {"incremental": tree, "clean": tree, "baseline": args.baseline_tree and args.baseline_tree.resolve()}
    run = Run(args.deadline, args.log)
    scratch = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR"), prefix="incremental-bench-"))
    run.progress(f"scratch {scratch}")
    rows = []
    try:
        for size in (int(n) for n in args.sizes.split(",")):
            deltas = [int(n) for n in args.deltas.split(",")]
            held = max(deltas)
            instance = scratch / "instance"  # the intake ledger is bound to this path
            shutil.rmtree(instance, ignore_errors=True)
            instance.mkdir()
            started = time.perf_counter()
            bench.build(instance, size + held, args.lines)
            full = json.loads((instance / bench.MANIFEST).read_text())
            run.progress(f"built fixture {size}+{held} in {time.perf_counter() - started:.0f}s")
            time.sleep(2.5)  # younger files are never trusted by the proof caches
            empty = save(instance, scratch / f"empty-{size}")
            published = {}
            for key in ("this", "baseline"):
                owner = tree if key == "this" else trees["baseline"]
                if owner is None or (key == "baseline" and "baseline" not in arms):
                    continue
                if run.left() < 60:
                    run.skipped += 1
                    run.progress(f"deadline: skipped initial publication for {key} at {size}")
                    continue
                restore(instance, empty)
                write_selection(instance, full, size, 0, bench.MANIFEST)
                result = spawn(owner, instance, "once", "", bench.MANIFEST, bench.POLICY, min(args.child_timeout, run.left()))
                run.progress(f"initial {key} publication {size}: {result['publish_s']}s ({result['publication']['mode']})")
                run.expected[(key, size)] = result["publish_s"]
                time.sleep(2.5)
                published[key] = save(instance, scratch / f"published-{key}-{size}")
            for arm in arms:
                base = published.get("baseline" if arm == "baseline" else "this")
                if base is None:
                    continue
                for state in args.states.split(","):
                    for delta in deltas:
                        times = []
                        for sample in range(args.samples):
                            guess = max([run.expected.get((arm, size, delta), 0), run.expected.get(("this", size), 0) / 4])
                            if run.left() < guess * 1.5 + 30:
                                run.skipped += 1
                                run.progress(f"deadline: skipped {arm} size={size} delta={delta} state={state} sample={sample}")
                                continue
                            work = instance
                            restore(work, base)
                            probe = write_selection(work, full, size, delta, bench.MANIFEST)
                            time.sleep(0.2)
                            if state == "cold":
                                drop_cache(work)
                            environment = {"LIBRARIAN_FULL_BUILD": "1"} if arm == "clean" else None
                            try:
                                result = spawn(trees[arm], work, "twice" if sample == 0 else "once", probe,
                                               bench.MANIFEST, bench.POLICY, min(args.child_timeout, run.left()), environment)
                            except (RuntimeError, subprocess.TimeoutExpired) as error:
                                run.failed += 1
                                run.emit({"arm": arm, "size": size, "delta": delta, "state": state, "sample": sample,
                                          "error": str(error)[-400:]})
                                continue
                            ok = (result["available"] and result["documents"] == size + (delta - delta // 2) - delta // 2
                                  and (not probe or result["probe_hits"] >= 1))
                            if not ok:
                                run.failed += 1
                            times.append(result["visible_s"])
                            run.expected[(arm, size, delta)] = max(run.expected.get((arm, size, delta), 0), result["visible_s"])
                            row = {"arm": arm, "size": size, "delta": delta, "state": state, "process": "cold",
                                   "sample": sample, "lines": args.lines, "load1": round(os.getloadavg()[0], 1),
                                   "ok": ok, **result}
                            rows.append(row)
                            run.emit(row)
                            run.progress(f"{arm} size={size} delta={delta} {state} #{sample}: {result['visible_s']}s "
                                         f"{result['publication']['mode']} verified={result['verified_in_full']} ok={ok}")
                        if times:
                            ordered = sorted(times)
                            run.emit({"summary": True, "arm": arm, "size": size, "delta": delta, "state": state,
                                      "n": len(times), "p50_s": round(statistics.median(ordered), 3),
                                      "p95_s": round(ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))], 3),
                                      "min_s": ordered[0], "max_s": ordered[-1]})
    finally:
        if not args.keep:
            shutil.rmtree(scratch, ignore_errors=True)
    status = 1 if run.failed else 2 if run.skipped else 0
    run.progress(f"exit {status} (failed={run.failed} skipped={run.skipped})")
    return status


if __name__ == "__main__":
    sys.exit(main())
