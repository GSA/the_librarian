## 2. Distribution and runtime

- **Packaging** is an explicit allowlist, `release-files.json`, built by
  `tools/package.py`. It excludes `.local`, `.venv`, databases, `data`, `sources`,
  `documents`, `*.local.*` files and symlinks. Evidence:
  `tests/test_workspace.py::test_clean_copy_and_policy_freshness` (the archive equals
  the allowlist and omits `policy.local.json`), `::test_empty_initialization`
  (the shipped toolkit seeds zero records),
  `tests/test_packaging.py::test_release_paths_rejects_missing_and_symlinked_files`
  and `::test_package_rejects_symlinked_output_parent`.
- **Allowlist coverage.** Every file tracked by Git is either listed in
  `release-files.json` or named in a short exclusion list with a reason
  (`PackageTests.UNPACKAGED_TRACKED`): `.kata.toml` (this repository's Kata
  binding), `.github/` (hosting and CI configuration) and `ruff.toml` (repository
  lint configuration no packaged code or test reads). Toolkit code, tests,
  diagnostics and documentation are packaged. Every manifest entry must be a
  tracked, existing file and none may match an exclusion. The check runs only in a
  Git checkout whose top level is the toolkit root and skips in packaged kits,
  which carry no `.git`. Packaged files are also checked to ensure zero
  instance-specific deployment identifiers appear in `release-files.json`.
  Evidence:
  `tests/test_packaging.py::PackageTests::test_manifest_covers_every_tracked_file`,
  `::PackageTests::test_release_files_contain_no_instance_deployment_identifiers`.
- **License.** The repository takes GSA's default project license: `LICENSE.md`
  (US-government public domain plus the CC0 1.0 Universal waiver), with matching
  `CONTRIBUTING.md` and `SECURITY.md`, all packaged. The adapter declares
  `license = "CC0-1.0"` and ships an identical `tools/context-mcp/LICENSE.md`
  (setuptools cannot read above the package directory). The repository vendors no
  third-party code; licenses of the fetched Docling environment and model assets
  are listed in `tools/extraction/README.md`. Evidence: `tests/test_license.py`.
- **Runtime checks.** `librarian-preflight` probes Python >= 3.14, `mcp==2.2.0`
  and SQLite FTS5 in the interpreter the adapter runs on, and the adapter refuses
  to start on an incomplete clone or a symlinked toolkit path
  (`tests/test_mcp.py`). The adapter never imports the toolkit as a package: it
  runs the reader CLIs with `cwd=--root` and loads `tools/policy.py` and the
  diagnostics writer by file path. The files it relies on are one set,
  `the_librarian_mcp.config.TOOLKIT_FILES`, which the root's `release-files.json`
  must contain (`tests/test_mcp.py::test_paths_are_derived_from_the_toolkit_root`). The runtime probe refuses, with a non-zero exit and an
  explicit diagnostic, Python below 3.14, any `mcp` version other than the pin,
  and missing FTS5, and reports the Python, SQLite and `mcp` versions and
  `fts5: true` when it passes (`tests/test_preflight.py`; the real probe runs in a
  child interpreter whose facts a temporary `sitecustomize` stubs). Only `mcp` is pinned exactly; `anyio` (`>=4.10,<5`)
  and `jsonschema` (`>=4.20,<5`) are ranges whose floors are those `mcp` 2.2.0
  requires on Python 3.14 (the suite passed at both floors and at the latest
  releases, 2026-11-16), and transitive dependencies are unpinned.
  `tools/context-mcp/pyproject.toml` is the only toolkit dependency declaration;
  the review-event and context-index import errors point to it. There is no lock file,
  image or installer, by decision (Kata 7jkt, 2026-11-13). Measured drift: two
  `.venv`s of the same commit already differed in anyio, pydantic, starlette,
  sse-starlette and other transitive patch versions, and the repository history and
  Kata show no incident or test failure traced to dependency resolution. The one
  dependency whose change breaks behavior (`mcp`) is pinned and refused by
  preflight. Revisit if a real instance fails or diverges because of an unpinned
  package; the first step then is to pin that package, not to add a lock file.
- **Fresh-start check.** `librarian-preflight --verify-start` (`preflight.fresh_start`)
  starts a new server process as a client does (default client environment, so no
  `PYTHONPATH` or inherited venv; working directory outside the instance; the
  console script beside the interpreter unless `--server-command` names the
  client's), calls `status` and one `search`, and fails with the server's stderr
  on a failed start, an error result, or any step over `--client-timeout-seconds`
  (default 60); it reports `initialize`/`status`/`search`/`total` timings. The
  upgrade procedure in the README requires it, because the store audits never start
  the server and running servers keep old code (the nfkc upgrade passed every audit
  while a fresh start failed with `ModuleNotFoundError: tools`; Kata 90t5).
  A fresh process is not a cold page cache, so timings are cold only when the host's
  cache is. Evidence: `tests/test_preflight.py::FreshStart` (working server,
  import failure, timeout, clean environment and cwd, CLI exit status) and the
  `package-smoke` job, which runs it on the unzipped package.
- **Optional Docling worker** runs in its own interpreter with pinned assets
  (`tests/test_docling.py::test_changed_profile_or_assets_cannot_match_prepared_identity`).
  Each conversion reads a private 0700/0400 copy of the assets made inside its own
  operation directory (about 0.15 s for 379 MB), so swapping the shared tree during
  inference, even with a restore, cannot change what the worker reads, and concurrent
  conversions share nothing
  (`tests/test_docling.py::AdapterProcess::test_conversion_reads_a_private_copy_that_later_swaps_cannot_change`,
  `::test_concurrent_conversions_get_distinct_private_copies`). The worker still hashes the
  copy against the pins and fails on any change to it. The PDF/image conversion children
  that make the copy set their file-size limit to admit the largest pinned asset (203 MB),
  not only their own output
  (`tests/test_pdf_image.py::HardeningTests::test_conversion_children_can_write_the_largest_pinned_model_asset`).
  Its direct dependencies are exact pins in `tools/extraction/requirements-docling.in`;
  `requirements-docling.txt` is the full Python 3.14 Linux CPU lock the worker
  enforces at runtime, and every direct pin must appear in it unchanged
  (`tests/test_docling.py::WorkerRequirements`).
  The reader needs none of it.
- **Continuous integration** (`.github/workflows/`) has three kinds of workflow.
  `ci.yml` runs on pull requests and pushes to `main` with Python 3.14 as three
  independent jobs, each with a timeout, a pip cache and least-privilege
  permissions (`contents: read`; a newer push to a PR cancels its superseded run).
  `lint` runs `ruff check` and the schema snapshot `--check`. `test` runs the
  unittest suite through `.github/scripts/run_tests.py` with `-X dev`, but with
  `PYTHONMALLOC=pymalloc` (the debug allocator `-X dev` implies cost about 70% of
  the run and `ResourceWarning` detection does not need it), and fails when the
  skipped-test set differs from `.github/expected-skips.txt`, in either direction.
  `package-smoke` (`.github/scripts/package-smoke.sh`) packages the toolkit, unzips
  it, builds a fresh venv from the copy, runs `tools.initialize`,
  `librarian-preflight` and an MCP `status`/`search` handshake, which is the path an
  adopter follows (`tests/test_mcp.py::MCPConfig::test_config_loads_in_a_clean_install_where_tools_is_not_importable`
  pins the import boundary it depends on). `docling.yml` provisions the pinned
  Docling runtime and models (cached; `.github/scripts/provision-docling.sh`) and
  runs the PDF/image `RuntimeTests` and the opt-in `RealWorkerTests` with an empty
  skip set, nightly, on demand and on pull requests touching the extraction code.
  `nightly.yml` runs the full suite under the debug allocator and, as an
  informational job, on Python 3.15. Every action is pinned to a commit SHA and
  Dependabot proposes updates. `ruff.toml` pins the ruff version and `py314`
  target and enforces only pyflakes (`F`), bugbear (`B`, minus `B007`/`B905`) and
  `SIM115`; formatting and line length are not enforced. Ruff is a CI/development
  tool, not a runtime dependency. The required checks for `main` are `lint`,
  `test` and `package-smoke`; the other jobs are informational.
- **Containers and the remote reader (Kata swsd).** `Containerfile` builds `reader`, `worker` and `worker-docling` from the
  release allowlist (`tools.package`) as numeric user `10001:10001`; `tools/container.py` is the entrypoint. One instance lives
  on one volume (`/var/lib/librarian`, `0700`) and the Collector's cohort inbox mounts read-only beside it. The split is by
  writer: the `intake` job is the only writer (job lock `.local/intake/worker.lock`, exit 75 when held; `cohort qualify`
  publishes by building a temporary index and `os.replace`), and `librarian-mcp --transport streamable-http` serves reads
  from a read-only mount. The container's index lives at `.local/context_index/` (set by `bootstrap` in
  `policy.local.json` on a new volume only) so the volume's toolkit files and its data never share a directory. The reader
  refuses to start when the volume's toolkit differs from the image's, because the index freshness fingerprint covers the reader
  code; `bootstrap` from the deployed image upgrades it. Reads open every store `mode=ro`; the one write a reader attempts is the
  best-effort validation cache (`read-validation.json`), so the worker's `store_audit` step records receipts first.
  `/readyz` runs the same `status` the tools use (stale or unreadable index: 503 with a fixed reason, no paths). Authentication
  is bearer tokens (files or environment, constant-time comparison, rotation by listing two) or a trusted proxy header; an
  unauthenticated non-loopback bind refuses to start. Not covered: TLS (terminate it at the proxy or load balancer), per-user
  authorization, rate limits, and live cloud deployment (`the_engineer#jmga`). Evidence: `tests/test_mcp_remote.py`
  (`Gate`, `Startup`, `LiveServer`: probes, auth, no write to the instance; `PublishedIndex`: stale index is 503 and refuses reads,
  a republished index is served without a restart, concurrent `build` against readers never returns a torn index),
  `tests/test_container.py` (`Bootstrap`: modes, idempotence, config copy, toolkit pinning; `Workers`: audit job, lock, step
  order; `Deployment`: image and example definitions). The images were also built and run with the reader on a read-only
  volume (`docker run -v ...:ro --read-only --cap-drop ALL`); that check is manual, not in CI.
- The first proof-of-concept installation is closed; this repository does not
  maintain or port from it. Its clean-copy tests only prove this repository's
  packaging and policy boundary.
