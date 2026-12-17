# Containers: intake worker and remote MCP reader

One image (`Containerfile`) builds three targets from the released toolkit (`tools.package`'s allowlist, so no
deployment names, policy, credentials or corpus data):

| Target | Role | Adds |
|---|---|---|
| `reader` | long-running remote MCP server | nothing: the smallest image |
| `worker` | scheduled intake/qualification job | `bubblewrap` for the sandboxed Office converters |
| `worker-docling` | worker for PDFs and images | the pinned Docling runtime and models (about 3 GB) |

Build: `docker build -f Containerfile --target reader -t librarian-reader .` (behind a TLS-inspecting proxy add
`--secret id=build-ca,src=/path/to/ca.pem`). The user is numeric `10001:10001` (build args `LIBRARIAN_UID` and
`LIBRARIAN_GID`); the Collector image uses the same pair, so shared volumes keep one owner and the stores' `0700`/`0600`
checks pass.

## Volume contract

| Path | Mode | Written by | Holds |
|---|---|---|---|
| `/var/lib/librarian` (`LIBRARIAN_INSTANCE_ROOT`) | `0700` | worker; the reader mounts it **read-only** | the instance: a copy of the toolkit, `config/*.local.json` (`0600`), `.local/` (catalog, review events, claim corrections, learnings, answer cards, intake ledger, `instance.json`), and the published index `.local/context_index/index.sqlite3` |
| `/mnt/intake-handoff/<profile>/cohort-inbox` | read-only | the Collector (`collector export cohort-inbox --material-only`) | the cohort the worker qualifies |
| `/etc/librarian` (`LIBRARIAN_CONFIG_DIR`) | read-only | operator (ConfigMap, Secret, EFS access point) | `*.local.json` files copied into the instance at `0600` by `bootstrap` |
| `/run/secrets/...` or env | read-only | orchestrator | credentials: the worker's `models.json` may name its key by reference (`"apiKey": "$USAI_API_KEY"`) so the orchestrator injects the value; the reader's MCP bearer token |

The volume must be owned by the container user (Docker: `chown 10001:10001`; Kubernetes: the `librarian-volume-init` Job in `deploy/kubernetes.yaml`, with no `fsGroup`, which some drivers apply by recursively changing modes; EFS: an access
point with POSIX uid/gid `10001` and `0700`). Use a filesystem with POSIX locks (NFSv4/EFS qualifies); the stores
use SQLite rollback journals and `flock`.

## Commands (`python -m tools.container`, the image entrypoint)

- `bootstrap`: creates the root at `0700`, copies the toolkit and `*.local.json`, initializes empty stores (catalog,
  review events, learnings, answer cards, intake ledger, empty index) and writes `policy.local.json` pointing the index at
  `.local/context_index/` on a **new** volume only. Idempotent. Run it from the image you deploy, with readers stopped,
  to upgrade the volume's toolkit, then `intake` or `audit` rebuilds what the new code needs.
- `verify-toolkit`: exit 3 when the volume's toolkit differs from the image's. `mcp`, `intake` and `audit` check this first,
  because the index freshness check binds the reader code and a mixed pair would refuse every read.
- `intake`: the single writer. Takes a job lock (`.local/intake/worker.lock`, exit 75 if held), then runs
  `cohort qualify` (ingest, extract, model-review, select, publish: the index is built to a temporary file and
  `os.replace`d in), `cohort publish`, `integrity audit --record`, `store_audit`. Inputs come from flags or `LIBRARIAN_*`
  variables (`PROFILE`, `ACTOR`, `MODEL`, `MODELS_CONFIG`, `CONTEXT`, `STANDING_POLICY`, `SELECTION_MANIFEST`); extra
  arguments after `--` go to `cohort qualify`. Exit 1 means a step reported findings; 2 an error; the first error stops the job.
- `audit`: the last two steps alone, for a nightly job.
- `mcp`: waits for an initialized instance, verifies the toolkit, then `exec`s the server with
  `--transport streamable-http`. Auth comes from `LIBRARIAN_MCP_TOKEN_FILES`, `LIBRARIAN_MCP_TOKEN_ENVS` or
  `LIBRARIAN_MCP_PROXY_HEADER` (+ `LIBRARIAN_MCP_PROXY_ALLOWED_FILE`). It never enables `--learning-writes`.

Standard output of `bootstrap`, `audit` and `intake` ends with one JSON report; step output goes to standard error.

## Reader behaviour

- `GET /healthz`: process is up (no data access). `GET /readyz`: the published index opens, passes its freshness check and
  answers `status` (cached 2 s); 503 `index-unavailable` or `index-stale` without paths or detail. Both are unauthenticated.
- `/mcp` and every other path: `401` without a valid bearer token (any listed token matches, so rotation is two tokens for
  a while) or, in proxy mode, without the configured header (and an allowed value when a subjects file is given). Proxy mode
  trusts the header, so the only route to the port must be the proxy. A non-loopback bind without authentication refuses to start.
- `--insecure-no-auth` (loopback only, for tests) serves without credentials; it is the only way to run without authentication.
- Stateless JSON responses: replicas need no session affinity.
- The stores open with SQLite `mode=ro`; a reader mounted read-only works after the worker's `store_audit` has recorded the
  validation receipts (a reader otherwise refreshes best-effort caches under `.local/` and the catalog's receipt; a read-only
  mount cannot, so the first `catalog` call would refuse until `audit` has run). On a SQLite build without `sqlite_dbpage` the review-event receipt is never persisted and readers validate that store themselves.
- A republished index is served on the next request with no restart (the reader opens the index per call; `os.replace` is atomic).
  A whole-index change (engine, policy, schema, a removed document) makes the index stale: reads refuse and `/readyz` returns 503 until the worker republishes. New or changed documents do not: readers serve the published snapshot and report them (see [snapshot reads](../docs/design/published-snapshot-reads.md)).

Examples: `deploy/compose.yaml`, `deploy/kubernetes.yaml`, `deploy/ecs.json`. They carry no names, secrets or ids.
Tests: `tests/test_container.py`, `tests/test_mcp_remote.py`.
