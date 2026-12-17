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


def scoped(tree, kind):
    """Selection-scoped and card reads with one pending (``pending``) or one deselected (``deselected``)
    document, on a synthetic instance. Counts the commands that refused and the ones that carried the
    snapshot fields, so a tree can be compared before and after the Carbon review fixes."""
    sys.path.insert(0, str(tree))
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        subprocess.run([sys.executable, "-c",
                        "import sys;from pathlib import Path;from tools.catalog import catalog_store as c;"
                        "from tools.review_events import event_store as e;from tools.intake import store as i;"
                        "r=Path(sys.argv[1]);c.initialize(r);e.initialize(r);i.initialize(r)", str(root)],
                       cwd=tree, check=True, capture_output=True)
        (root / "documents").mkdir()
        (root / "config").mkdir()
        manifest = root / "config/selection.json"
        names = [f"documents/d{n}.md" for n in range(4)]
        for number, name in enumerate(names):
            (root / name).write_text(f"# Doc {number}\n\nword{number}x\n")
        config = {"schema_version": 1, "audience": "authorized-local", "context_rules": {}, "renditions": [],
                  "documents": [{"path": n, "role": "doc", "context": []} for n in names]}
        manifest.write_text(json.dumps(config))
        base = ["--manifest", str(manifest)]
        assert cli(tree, root, *base, "build")[0] == 0
        if kind == "pending":
            (root / "documents/new.md").write_text("# New\n\nnewword\n")
            config["documents"].append({"path": "documents/new.md", "role": "doc", "context": []})
        else:
            config["documents"] = config["documents"][:-1]
        manifest.write_text(json.dumps(config))
        commands = [("catalog", "--selected", "--summary"), ("review-events",),
                    ("omission", "--path", "documents/d0.md"), ("match-cards", "What is word one?"),
                    ("search", "word0x"), ("outline", "documents/d0.md")]
        refused = stamped = 0
        for command in commands:
            code, out, _ = cli(tree, root, *base, *command)
            refused += code != 0
            stamped += code == 0 and "pending_documents" in json.loads(out)
        served = 0
        if kind == "deselected":
            code, out, _ = cli(tree, root, *base, "get", names[-1])
            served = int(code == 0 and "pieces" in json.loads(out))
        return {"scenario": kind, "commands": len(commands), "refused": refused,
                "carrying_snapshot_fields": stamped, "deselected_document_served": served}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tree", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--published", type=int, default=20)
    parser.add_argument("--added", type=int, default=5)
    args = parser.parse_args(argv)
    tree = args.tree.resolve()
    print(json.dumps(run(tree, args.published, args.added), sort_keys=True))
    for kind in ("pending", "deselected"):
        print(json.dumps(scoped(tree, kind), sort_keys=True))


if __name__ == "__main__":
    main()
