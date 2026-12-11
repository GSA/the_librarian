"""Container entrypoint: seed and verify an instance volume, run the intake worker, start the remote MCP server.

One image holds the released toolkit under ``/opt/librarian``; the persistent volume (``--instance-root``,
default ``/var/lib/librarian``) holds one instance: a verbatim copy of that toolkit (the adapter treats only a
complete clone as a trusted root), ``config/*.local.json``, and every store under ``.local/``.

* ``bootstrap``: create the root at 0700, copy the toolkit, copy ``*.local.json`` from ``--config-dir`` at 0600,
  and initialize empty stores on a new volume. Idempotent; never touches an initialized instance's data.
* ``verify-toolkit``: exit 3 unless the volume's toolkit is byte-identical to this image's.
* ``intake``: the single-writer job: ``cohort qualify`` (ingest, review, select, atomically publish the index),
  ``cohort publish``, ``integrity audit --record``, ``store_audit``. Refuses to run beside another worker.
* ``audit``: only the last two steps (a scheduled verification job).
* ``mcp``: verify the toolkit, then replace this process with the read-only Streamable-HTTP server.

Exit status: 0 done; 1 the job finished but a step reported findings; 2 error or usage; 3 toolkit mismatch;
75 another worker holds the lock (retry later).
"""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time

from tools import package, policy

TOOLKIT = Path(__file__).resolve().parents[1]
INSTANCE_ENV, CONFIG_ENV, PROFILE_ENV = "LIBRARIAN_INSTANCE_ROOT", "LIBRARIAN_CONFIG_DIR", "LIBRARIAN_PROFILE"
DEFAULT_INSTANCE, DEFAULT_CONFIG, HANDOFF = "/var/lib/librarian", "/etc/librarian", "/mnt/intake-handoff"
# The published index lives beside the stores under ``.local``, away from the seeded toolkit files.
CONTAINER_STORAGE_ROOTS = {"context_index_db": ".local/context_index/index.sqlite3"}
CONFIG_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]*\.local\.json$")
STANDING_POLICY, SELECTION = "config/standing-policy.local.json", "config/selection.local.json"
EX_BUSY, EX_MISMATCH = 75, 3


class Refused(Exception):
    def __init__(self, message, code=2):
        super().__init__(message)
        self.code = code


def _write_atomic(path: Path, data: bytes, mode: int):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise Refused(f"Refusing to replace a non-regular file: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".seed-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        if os.path.lexists(temporary):
            os.unlink(temporary)
        raise


def toolkit_digest(base: Path, names) -> str:
    """One hash over the named release files under ``base``; a missing or symlinked file changes it."""
    digest = hashlib.sha256()
    for name in sorted(names):
        path = base / name
        digest.update(name.encode() + b"\0")
        digest.update(b"missing" if path.is_symlink() or not path.is_file()
                      else hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def verify_toolkit(root: Path):
    names = package.load_release_manifest(TOOLKIT)
    expected, found = toolkit_digest(TOOLKIT, names), toolkit_digest(root, names)
    if expected != found:
        raise Refused("The instance volume holds a different toolkit than this image: run `bootstrap` from "
                      "this image (with the readers stopped) to upgrade it, then rebuild the index.", EX_MISMATCH)
    return expected


def private_root(root: Path):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise Refused(f"Instance root is not a directory: {root}")
    if info.st_uid != os.geteuid():
        raise Refused(f"Instance root is owned by uid {info.st_uid}, not {os.geteuid()}: {root}; "
                      "give the volume to the container user (fsGroup, access point or chown)")
    if stat.S_IMODE(info.st_mode) != 0o700:
        root.chmod(0o700)


def seed_toolkit(root: Path) -> int:
    changed = 0
    for name, source in package.release_paths(TOOLKIT):
        data = source.read_bytes()
        target = root / name
        if target.is_file() and not target.is_symlink() and target.read_bytes() == data:
            continue
        _write_atomic(target, data, 0o644)
        changed += 1
    return changed


def seed_config(root: Path, config_dir: Path, initialized: bool) -> list[str]:
    """Copy ``*.local.json`` from the mounted config directory; the mount is the source of truth."""
    copied = []
    if config_dir.is_dir():
        for source in sorted(config_dir.iterdir()):
            if not CONFIG_NAME.fullmatch(source.name):
                continue
            # A Kubernetes ConfigMap or Secret mount is a symlink farm; read through it, write a regular file.
            if not source.is_file():
                raise Refused(f"Config entry is not a file: {source}")
            data = source.read_bytes()
            try:
                json.loads(data)
            except ValueError as error:
                raise Refused(f"Config file is not valid JSON: {source.name}") from error
            target = root / "config" / source.name
            if not (target.is_file() and not target.is_symlink() and target.read_bytes() == data
                    and stat.S_IMODE(target.stat().st_mode) == 0o600):
                _write_atomic(target, data, 0o600)
                copied.append(source.name)
    target = root / "config/policy.local.json"
    if not initialized and not target.exists():
        # Storage layout is fixed when the instance is initialized, so the default is only ever written then.
        _write_atomic(target, (json.dumps({"storage_roots": CONTAINER_STORAGE_ROOTS}, indent=2) + "\n").encode(),
                      0o600)
        copied.append(target.name)
    return copied


def run(root: Path, module: str, *arguments: str, check=True, capture=False):
    # Steps report on stderr so stdout stays this command's one JSON report.
    result = subprocess.run([sys.executable, "-B", "-m", module, *arguments], cwd=root, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE if capture else sys.stderr, stderr=subprocess.PIPE if capture else None,
                            text=True, check=False)
    if check and result.returncode:
        raise Refused(f"{module} failed (exit {result.returncode})" +
                      (f": {result.stderr.strip()}" if capture and result.stderr else ""))
    return result


def bootstrap(root: Path, config_dir: Path) -> dict:
    private_root(root)
    (root / ".local").mkdir(mode=0o700, exist_ok=True)
    with (root / ".local/bootstrap.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Refused("Another bootstrap is running", EX_BUSY) from error
        initialized = (root / policy.INSTANCE_FILE).is_file()
        seeded = seed_toolkit(root)
        configs = seed_config(root, config_dir, initialized)
        if not initialized:
            run(root, "tools.initialize", "--root", str(root))
        intake_home = root / policy.storage_roots(root)["intake_home"]
        if not intake_home.exists():
            run(root, "tools.intake.cli", "--root", str(root), "initialize")
    return {"command": "bootstrap", "root": str(root), "initialized_now": not initialized,
            "toolkit_files_written": seeded, "config_files_written": configs}


def worker_lock(root: Path):
    """The job-level single-writer lock. (``intake/writer.lock`` is the ledger's own per-operation lock;
    holding it here would block the ledger's later lock attempts from this same job.)"""
    path = root / policy.storage_roots(root)["intake_home"] / "worker.lock"
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        os.close(descriptor)
        raise Refused("Another intake worker is running", EX_BUSY) from error
    return descriptor


def index_path(root: Path) -> str:
    return policy.storage_roots(root)["context_index_db"]


def audit_steps(root: Path):
    return [("integrity-audit", ["tools.context_index.integrity", "--root", str(root), "audit", "--record"]),
            ("store-audit", ["tools.store_audit", "--root", str(root)])]


def intake_steps(root: Path, args, extra):
    qualify = ["tools.intake.cohort", "qualify", "--root", str(root), "--inbox", str(args.inbox),
               "--system", args.system, "--actor", args.actor, "--policy", args.policy,
               "--manifest", args.manifest, "--models-config", str(args.models_config), "--model", args.model,
               "--index", index_path(root)]
    for locator in args.context:
        qualify += ["--context", locator]
    publish = ["tools.intake.cohort", "publish", "--root", str(root), "--policy", args.policy,
               "--manifest", args.manifest, "--index", index_path(root)]
    return [("qualify", qualify + extra), ("publish", publish), *audit_steps(root)]


def run_steps(root: Path, steps, runner=run) -> dict:
    """Run the steps in order. Exit 0 and 1 continue (1 is a finding); anything else (an error, a signal's
    negative code, a shell's 127 or 137) stops the job with exit 2 and keeps the step's own code in the report."""
    report, worst = [], 0
    for name, argv in steps:
        code = runner(root, argv[0], *argv[1:], check=False).returncode
        report.append({"step": name, "exit": code})
        if code not in (0, 1):
            return {"steps": report, "exit": 2}
        worst = max(worst, code)
    return {"steps": report, "exit": worst}


def environment_list(value):
    return [item for item in re.split(r"[\s,]+", value or "") if item]


def parser():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--instance-root", type=Path, default=Path(os.environ.get(INSTANCE_ENV, DEFAULT_INSTANCE)))
    p.add_argument("--config-dir", type=Path, default=Path(os.environ.get(CONFIG_ENV, DEFAULT_CONFIG)))
    commands = p.add_subparsers(dest="command", required=True)
    commands.add_parser("bootstrap")
    commands.add_parser("verify-toolkit")
    commands.add_parser("audit")
    profile = os.environ.get(PROFILE_ENV)
    intake = commands.add_parser("intake", help="extra arguments after -- go to `cohort qualify`")
    intake.add_argument("--inbox", type=Path, default=os.environ.get("LIBRARIAN_INBOX") or (
        Path(HANDOFF) / profile / "cohort-inbox" if profile else None))
    intake.add_argument("--system", default=os.environ.get("LIBRARIAN_SYSTEM") or profile)
    intake.add_argument("--actor", default=os.environ.get("LIBRARIAN_ACTOR"))
    intake.add_argument("--model", default=os.environ.get("LIBRARIAN_MODEL"))
    intake.add_argument("--models-config", type=Path,
                        default=os.environ.get("LIBRARIAN_MODELS_CONFIG") or None)
    intake.add_argument("--context", action="append",
                        default=environment_list(os.environ.get("LIBRARIAN_CONTEXT")))
    intake.add_argument("--policy", default=os.environ.get("LIBRARIAN_STANDING_POLICY", STANDING_POLICY))
    intake.add_argument("--manifest", default=os.environ.get("LIBRARIAN_SELECTION_MANIFEST", SELECTION))
    mcp = commands.add_parser("mcp", help="extra arguments after -- go to the_librarian_mcp.server")
    mcp.add_argument("--host", default=os.environ.get("LIBRARIAN_MCP_HOST", "0.0.0.0"))
    mcp.add_argument("--port", type=int, default=int(os.environ.get("LIBRARIAN_MCP_PORT", "8080")))
    mcp.add_argument("--wait-seconds", type=float,
                     default=float(os.environ.get("LIBRARIAN_WAIT_SECONDS", "120")),
                     help="wait this long for the intake worker to create the instance")
    return p


def serve_arguments(root: Path, args, extra) -> list[str]:
    argv = ["-m", "the_librarian_mcp.server", "--root", str(root), "--transport", "streamable-http",
            "--host", args.host, "--port", str(args.port)]
    for name in environment_list(os.environ.get("LIBRARIAN_MCP_TOKEN_FILES")):
        argv += ["--bearer-token-file", name]
    for name in environment_list(os.environ.get("LIBRARIAN_MCP_TOKEN_ENVS")):
        argv += ["--bearer-token-env", name]
    header = os.environ.get("LIBRARIAN_MCP_PROXY_HEADER")
    if header:
        argv += ["--proxy-auth-header", header]
        if os.environ.get("LIBRARIAN_MCP_PROXY_ALLOWED_FILE"):
            argv += ["--proxy-allowed-subjects-file", os.environ["LIBRARIAN_MCP_PROXY_ALLOWED_FILE"]]
    return argv + extra


def main(argv=None):
    raw = list(sys.argv[1:] if argv is None else argv)
    extra = []
    if "--" in raw:
        split = raw.index("--")
        raw, extra = raw[:split], raw[split + 1:]
    args = parser().parse_args(raw)
    root = args.instance_root
    try:
        if args.command == "bootstrap":
            print(json.dumps(bootstrap(root, args.config_dir)))
            return 0
        if args.command == "mcp":
            deadline = time.monotonic() + args.wait_seconds
            while not (root / policy.INSTANCE_FILE).is_file():
                if time.monotonic() >= deadline:
                    raise Refused(f"No initialized instance at {root}; run the intake worker's bootstrap first")
                time.sleep(1)
            verify_toolkit(root)
            os.chdir(root)
            os.execv(sys.executable, [sys.executable, *serve_arguments(root, args, extra)])
        if not (root / policy.INSTANCE_FILE).is_file():
            raise Refused(f"No initialized instance at {root}; run `bootstrap`")
        verify_toolkit(root)
        if args.command == "verify-toolkit":
            print(json.dumps({"command": "verify-toolkit", "ok": True}))
            return 0
        if args.command == "audit":
            lock = worker_lock(root)
            report = run_steps(root, audit_steps(root))
        else:
            missing = [name for name in ("inbox", "system", "actor", "model", "models_config") if not getattr(args, name)]
            if missing or not args.context:
                raise Refused("intake needs " + ", ".join(
                    "--" + n.replace("_", "-") for n in [*missing, *([] if args.context else ["context"])]) +
                    " (or the matching LIBRARIAN_* variables)")
            if not args.inbox.is_dir():
                raise Refused(f"Cohort inbox is not a directory: {args.inbox}")
            if not (root / args.policy).is_file():
                raise Refused(f"Standing policy is missing: {root / args.policy}")
            lock = worker_lock(root)
            report = run_steps(root, intake_steps(root, args, extra))
        os.close(lock)
        print(json.dumps({"command": args.command, **report}))
        return report["exit"]
    except Refused as error:
        print(f"container: {error}", file=sys.stderr)
        return error.code
    except (OSError, ValueError) as error:
        print(f"container: {type(error).__name__}: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
