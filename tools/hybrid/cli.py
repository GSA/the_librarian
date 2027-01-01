"""``python -m tools.hybrid``: plan, embed and report the derived vector store (Kata bdq2).

``plan`` reads the published index and embeds nothing: vector count, store size and embedding calls for a scope.
``embed`` embeds what is missing (``--max-calls`` bounds paid calls; a run over the bound stops and says so).
``status`` reports vector readiness. Output is JSON with counts only."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sys

from tools import policy
from tools.context_index.context_index import IndexError_, no_symlinks, readonly, validate_db_path
from tools.hybrid import plan, providers, store as vectors

TOOLKIT = Path(__file__).resolve().parents[2]


def parser():
    value = argparse.ArgumentParser(prog="python -m tools.hybrid", description=__doc__, allow_abbrev=False)
    value.add_argument("--root", type=Path, default=TOOLKIT)
    value.add_argument("--db", type=Path)
    commands = value.add_subparsers(dest="command", required=True)
    dry = commands.add_parser("plan", help="Dry run: vectors, store size and embedding calls for a scope")
    dry.add_argument("--scope", choices=("normal", "all"))
    dry.add_argument("--max-chars", type=int)
    dry.add_argument("--dimension", type=int)
    run = commands.add_parser("embed", help="Embed the passages that have no vector under the configured fingerprint")
    run.add_argument("--max-calls", type=int, help="Stop before more than this many embedding calls")
    commands.add_parser("status", help="Vector readiness against the published index")
    return value


def _settings(root):
    config = providers.load(root)
    if config is None:
        raise providers.EmbeddingFailure("not-configured", f"no {providers.CONFIG}; see docs/design/hybrid-search.md")
    return config


def run(args):
    root = no_symlinks(args.root)
    config = _settings(root)
    db = validate_db_path(root, args.db or root / policy.validate_instance_roots(root)["context_index_db"])
    with closing(readonly(db)) as connection:
        if args.command == "status":
            with vectors.readable(db) as store:
                return {"command": "status", **vectors.readiness(connection, store, config)}
        if args.command == "plan":
            with vectors.readable(db) as store:
                return {"command": "plan", "fingerprint": config.fingerprint, "provider": config.kind,
                        **plan.estimate(connection, config, store=store, scope=args.scope,
                                        max_chars=args.max_chars, dimension=args.dimension)}
        counts = vectors.sync(connection, db, config, providers.build(config), limit_calls=args.max_calls)
        with vectors.readable(db) as store:
            return {"command": "embed", "counts": counts, **vectors.readiness(connection, store, config)}


def main(argv=None):
    try:
        print(json.dumps(run(parser().parse_args(argv)), indent=2))
        return 0
    except (providers.EmbeddingFailure, IndexError_, OSError, ValueError) as error:
        print(f"hybrid: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
