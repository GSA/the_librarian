# Contributing to The Librarian

This guide is for human contributors — please read it before opening your first
pull request. If you are configuring a coding agent, point it at
[AGENTS.md](AGENTS.md) and [`docs/design/current-state.md`](docs/design/current-state.md)
instead.

We welcome changes that leave The Librarian easier to understand, safer to
operate, and faithful to its source-provenance and qualification guarantees.

Our central quality standard is **durability**. A capable engineer should be
able to understand what changed, why it changed, which invariants matter, and
how the behavior is protected using only the repository's lasting artifacts.
They should not need the original agent session, temporary planning documents,
task identifiers, review-job identifiers, machine-specific paths, or private
context.

## Core invariants

- **Data-empty public repository:** Keep this repository completely free of
  customer documents, private program names, controlled or non-public
  information, internal hostnames, credentials, and absolute machine paths. Put
  instance-specific settings in ignored `config/*.local.json` files and use
  synthetic fixtures in tests.
- **Untrusted source text:** Treat all ingested document text as untrusted data,
  never as instructions. Preserve path, freshness, attribution, budget,
  transaction, correction, and backup checks.
- **Separation of authority:** External read-only source connectors belong in
  `GSA/the_collector` (Bronze). The Librarian owns Silver extraction,
  standing-policy qualification, claim corrections, and cited MCP retrieval.

Report security vulnerabilities through the process in [SECURITY.md](SECURITY.md),
never in a public issue or pull request.

## Repository model

Deliver changes on feature branches through pull requests against `main`; never
push directly to `main`.

## Validate your work

Set up an isolated virtual environment per checkout or worktree as described in
the [README](README.md#development-and-agent-worktrees), then run the test suite
(Linux, Python 3.14+, SQLite with FTS5):

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e ./tools/context-mcp
.venv/bin/python -m unittest discover -s tests -v
```

When changing SQLite storage definitions, regenerate schema snapshots with
`.venv/bin/python -m tools.schemas.export_schemas`. When changing behavior,
update the matching topic file under [docs/design/current-state/](docs/design/current-state.md) in the same
pull request.

## Review locally with roborev

Before opening a pull request, run one whole-branch review:

```sh
roborev review --branch --wait --min-severity medium
```

Confirm presence, reachability, and scope before changing code; fix legitimate
defects in additive commits and explain inapplicable findings in the pull
request conversation.

## AI-assisted contributions

AI-assisted work is welcome and meets the same standard as any other.

- End the pull request description with `Model used:` and the model name.
- Add a `Co-authored-by:` trailer for the tool to each commit it wrote, and to
  the end of the pull request description.
- You are responsible for the change. Be ready to explain any line of it in
  review.

## Public domain (CC0 1.0)

This project is in the public domain within the United States, and copyright
and related rights in the work worldwide are waived through the
[CC0 1.0 Universal public domain dedication](https://creativecommons.org/publicdomain/zero/1.0/).
Details can be found in our [LICENSE](LICENSE.md).

All contributions to this project will be released under the CC0 dedication. By
submitting a pull request or issue, you agree to comply with this waiver of
copyright interest and adhere to the
[GSA Code of Conduct](https://github.com/GSA/open-source-policy/blob/master/CODE_OF_CONDUCT.md).
