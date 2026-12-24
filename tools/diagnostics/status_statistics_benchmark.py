#!/usr/bin/env python3
"""Synthetic status benchmark: readiness cost against section count (Kata x9yz).

For each size it builds one synthetic instance (``--documents`` Markdown documents of ``--sections`` headed
sections each, so the index holds documents x sections section rows and a realistic multi-section shape),
publishes it with the measured tree, then (the engine fingerprint is unchanged by this feature, so both trees read the same published file) times the index CLI in a fresh process per sample:

* ``status`` (this tree: readiness, no section read), ``status --statistics`` (this tree: the exact counts), and,
  with ``--baseline-tree`` (a checkout of main before this change), the baseline ``status``, which still counted
  every section.

A ``count-functions`` row times the two count functions alone on the published index (one run on a connection with no SQLite page cache): ``readiness_*`` is what readiness pays and ``statistics_*`` what ``--statistics``
and every status before this change paid; ``*_read_mb`` is the bytes the process read from the file (``rchar``,
the same whether or not the host's page cache is warm, so it shows what a cold cache would have to fetch). Each arm row reports the median wall seconds, the section rows the index holds, and for the measured tree the
number of SQL statements that read the ``sections`` table or aggregate confidence reasons (counted with
SQLite's trace callback), which is the scaling evidence that does not depend on the host: it is 0 for
readiness at every size. Timings vary with the host and cache state; compare arms within one run.

Bounded and observable: ``--deadline`` caps the whole run (work that would not finish is skipped and recorded),
every result is one JSON line on stdout and in ``--log``, progress goes to stderr, and the exit status is 0
(complete), 2 (deadline skipped work) or 1 (a measurement failed). Synthetic data only.

    python3 tools/diagnostics/status_statistics_benchmark.py --documents 200,800 --sections 40 \\
        --baseline-tree ../main-checkout --deadline 900 --log status.jsonl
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

TRACE = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from tools.context_index import cli, context_index as index
seen = []
real = index.readonly
def traced(path):
    connection = real(path)
    connection.set_trace_callback(seen.append)
    return connection
cli.readonly = traced
sys.stdout = sys.stderr
code = cli.main(sys.argv[2:])
sys.stdout = sys.__stdout__
text = [s.lower() for s in seen]
print(json.dumps({"exit": code, "scanning_statements": sum("from sections" in s or "json_each" in s for s in text)}))
"""


COUNTS = r"""
import json, sys, time
from contextlib import closing
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from tools.context_index import context_index as index, index_counts
def rchar():
    for line in Path("/proc/self/io").read_text().splitlines():
        if line.startswith("rchar:"):
            return int(line.split()[1])
out = {}
for name in ("readiness", "statistics"):  # a fresh connection each, so neither warms the other's pages in SQLite
    with closing(index.readonly(Path(sys.argv[2]))) as connection:
        connection.execute("PRAGMA cache_size=0")
        before, start = rchar(), time.perf_counter()
        getattr(index_counts, name)(connection)
        out[name + "_s"], out[name + "_read_mb"] = round(time.perf_counter() - start, 4), round((rchar() - before) / 1e6, 2)
print(json.dumps(out))
"""


class Deadline(Exception):
    """The whole-run deadline passed; the work in hand is skipped, not a failed measurement."""


END = [float("inf")]


def run(argv, **options):
    """``subprocess.run`` bounded by what is left of the whole-run deadline."""
    left = END[0] - time.monotonic()
    if left < 1:
        raise Deadline()
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=left, **options)
    except subprocess.TimeoutExpired as error:
        raise Deadline() from error


def document(number, sections, lines):
    parts = [f"# Document {number}\n\nSynthetic overview {number}.\n"]
    parts += [f"\n## Section {number}-{n}\n\n" + f"Synthetic text for section {n} of document {number}. " * lines + "\n"
              for n in range(sections)]
    return "".join(parts)


def build_instance(tree, root, documents, sections, lines):
    (root / "documents").mkdir(parents=True)
    (root / "config").mkdir()
    entries = []
    for number in range(documents):
        if time.monotonic() > END[0]:
            raise Deadline()
        name = f"documents/d{number:05d}.md"
        (root / name).write_text(document(number, sections, lines))
        entries.append({"path": name, "role": "doc", "context": []})
    manifest = root / "config/selection.json"
    manifest.write_text(json.dumps({"schema_version": 1, "audience": "authorized-local", "documents": entries,
                                    "context_rules": {}, "renditions": []}))
    db = root / "tools/context_index/.local/index.sqlite3"
    command(tree, root, manifest, db, "build")
    return manifest, db


def command(tree, root, manifest, db, *operation):
    argv = [sys.executable, "-m", "tools.context_index.cli", "--root", str(root), "--manifest", str(manifest),
            "--db", str(db), *operation]
    start = time.perf_counter()
    done = run(argv, cwd=tree, env={**os.environ, "PYTHONPATH": str(tree)})
    seconds = time.perf_counter() - start
    if done.returncode:
        raise RuntimeError(done.stderr[-800:])
    return seconds, json.loads(done.stdout)


def traced(tree, root, manifest, db, *operation):
    done = run([sys.executable, "-c", TRACE, str(tree), "--root", str(root), "--manifest", str(manifest),
                "--db", str(db), *operation], cwd=tree)
    if done.returncode:
        raise RuntimeError(done.stderr[-800:])
    return json.loads(done.stdout.strip().splitlines()[-1])["scanning_statements"]


def count_times(tree, db):
    """Seconds and bytes read by the readiness counts and by the exact statistics on the published index itself."""
    done = run([sys.executable, "-c", COUNTS, str(tree), str(db)])
    if done.returncode:
        raise RuntimeError(done.stderr[-800:])
    return json.loads(done.stdout.strip().splitlines()[-1])


def emit(row, log):
    line = json.dumps(row, sort_keys=True)
    print(line, flush=True)
    if log:
        with open(log, "a") as stream:
            stream.write(line + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tree", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--baseline-tree", type=Path, help="checkout of main before this change")
    parser.add_argument("--documents", default="100,400", help="comma list of document counts")
    parser.add_argument("--sections", type=int, default=30, help="headed sections per document")
    parser.add_argument("--text-repeat", type=int, default=20, help="sentences of text per section (about 55 bytes each)")
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--deadline", type=int, default=900, help="seconds for the whole run")
    parser.add_argument("--log", type=Path)
    args = parser.parse_args(argv)
    END[0] = end = time.monotonic() + args.deadline
    skipped, failed = 0, 0
    tree = args.tree.resolve()
    arms = [("readiness", tree, ("status",)), ("statistics", tree, ("status", "--statistics"))]
    if args.baseline_tree:
        arms.append(("baseline", args.baseline_tree.resolve(), ("status",)))
    scratch = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR"), prefix="status-bench-"))
    try:
        for count in (int(item) for item in args.documents.split(",")):
            if end - time.monotonic() < 5:
                skipped += 1
                print(f"skipped {count} documents: deadline", file=sys.stderr)
                continue
            root = scratch / f"d{count}"
            print(f"building {count} documents x {args.sections} sections", file=sys.stderr, flush=True)
            try:
                manifest, db = build_instance(tree, root, count, args.sections, args.text_repeat)
                emit({"documents": count, "sections": count * (args.sections + 1), "arm": "count-functions",
                      "index_mb": round(db.stat().st_size / 1e6, 1), **count_times(tree, db)}, args.log)
                for name, arm_tree, operation in arms:
                    if end - time.monotonic() < 5:
                        skipped += 1
                        continue
                    times = [command(arm_tree, root, manifest, db, *operation)[0] for _ in range(args.samples)]  # each bounded by run()
                    row = {"documents": count, "sections": count * (args.sections + 1), "arm": name,
                           "median_s": round(statistics.median(times), 3), "samples": args.samples,
                           "scanning_statements": None if name == "baseline" else traced(
                               arm_tree, root, manifest, db, *operation)}
                    emit(row, args.log)
            except Deadline:
                skipped += 1
                print(f"skipped the rest of {count} documents: deadline", file=sys.stderr)
            except (RuntimeError, subprocess.SubprocessError, OSError, ValueError) as error:
                failed += 1
                print(f"failed at {count} documents: {error}", file=sys.stderr)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return 1 if failed else 2 if skipped else 0


if __name__ == "__main__":
    sys.exit(main())
