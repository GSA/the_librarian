#!/usr/bin/env python3
"""Before/after eval of snapshot reads (Kata zdda), on a synthetic corpus in a temporary instance.

Publishes N documents, then selects K new ones (pending), edits one published document and runs the
read commands of the CLI over the unrelated documents. Reports body-free counts as JSON: reads that
refused, pending documents reported, reads of the edited document served as fresh, and the publish
cycles until the K documents are searchable (one build). Run it from a checkout (``--tree``) to compare
a toolkit before and after: ``python3 tools/diagnostics/snapshot_eval.py --tree PATH``.
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def cli(tree, root, *operation):
    done = subprocess.run([sys.executable, "-m", "tools.context_index.cli", "--root", str(root), *operation],
                          cwd=tree, capture_output=True, text=True)
    return done.returncode, done.stdout, done.stderr


def run(tree, published, added):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        (root / "documents").mkdir()
        (root / "config").mkdir()
        manifest = root / "config/selection.json"

        def document(number):
            path = f"documents/d{number:03d}.md"
            (root / path).write_text(f"# Doc {number}\n\nterm{number}x is documented here.\n")
            return {"path": path, "role": "doc", "context": []}
        config = {"schema_version": 1, "audience": "authorized-local", "context_rules": {}, "renditions": [],
                  "documents": [document(n) for n in range(published)]}
        manifest.write_text(json.dumps(config))
        base = ["--manifest", str(manifest)]
        code, _, err = cli(tree, root, *base, "build")
        assert code == 0, err
        config["documents"] += [document(n) for n in range(published, published + added)]
        manifest.write_text(json.dumps(config))
        (root / "documents/d000.md").write_text("# Doc 0\n\nterm0x was edited after publication.\n")
        reads = [("search", f"term{n}x") for n in range(1, published)] + \
                [("get", f"documents/d{n:03d}.md") for n in range(1, published)]
        refused = pending = 0
        for operation in reads:
            code, out, _ = cli(tree, root, *base, *operation)
            refused += code != 0
            pending = max(pending, json.loads(out).get("pending_documents", 0) if code == 0 else 0)
        code, out, _ = cli(tree, root, *base, "get", "documents/d000.md")
        edited = json.loads(out) if code == 0 else {}
        served_fresh = int(code == 0 and edited.get("status") != "stale" and "pieces" in edited)
        code, out, _ = cli(tree, root, *base, "search", "term0x")
        served_fresh += int(code == 0 and any(hit["path"] == "documents/d000.md" for hit in json.loads(out)["hits"]))
        started = time.monotonic()
        code, _, err = cli(tree, root, *base, "build")
        cycles = 1 if code == 0 else None
        code, out, _ = cli(tree, root, *base, "search", f"term{published}x")
        searchable = code == 0 and bool(json.loads(out)["hits"])
        return {"published": published, "added": added, "unrelated_reads": len(reads),
                "refused_reads": refused, "pending_reported": pending,
                "edited_document_reads_served_as_fresh": served_fresh,
                "publish_cycles_until_added_searchable": cycles if searchable else None,
                "publish_seconds": round(time.monotonic() - started, 2)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tree", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--published", type=int, default=20)
    parser.add_argument("--added", type=int, default=5)
    args = parser.parse_args(argv)
    print(json.dumps(run(args.tree.resolve(), args.published, args.added), sort_keys=True))


if __name__ == "__main__":
    main()
