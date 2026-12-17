"""The shared synthetic golden anchor fixture, imported from docbank by pinned commit (Kata dhtr).

docbank owns the section anchor grammar (``docbank-section-anchor/v1``) and commits one set of synthetic
renditions with their expected anchors under ``document/testdata/anchors/golden-v1/`` (docbank#sdts). This
repository mirrors those files, never edits them: ``python -m tests.docbank_anchor_fixture sync <docbank
checkout>`` writes every file from ``PINNED_COMMIT`` with ``git show`` and records each file's SHA-256 in
``MANIFEST.json``. ``verify_mirror`` fails on a hand edit; ``verify_against_checkout`` (``python -m tests.docbank_anchor_fixture verify <checkout>``) compares the
mirror with the pinned commit of a docbank checkout; CI has none, so its logic is tested on a synthetic
repository. To move the pin, change ``PINNED_COMMIT`` and
run ``sync``.
"""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

PINNED_COMMIT = "59513c0894a52b8a3342dc98a3ee18beb668ea2e"
SOURCE_DIR = "document/testdata/anchors/golden-v1"
MIRROR = Path(__file__).resolve().parent / "docbank_anchor_golden"
MANIFEST = MIRROR / "MANIFEST.json"


def _git(checkout, *args):
    return subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, check=True).stdout


def sync(checkout):
    """Rewrite the mirror from ``PINNED_COMMIT`` of the docbank checkout."""
    names = sorted(name.rsplit("/", 1)[1] for name in
                   _git(checkout, "ls-tree", "--name-only", PINNED_COMMIT, SOURCE_DIR + "/").decode().split())
    files = {}
    for name in names:
        data = _git(checkout, "show", f"{PINNED_COMMIT}:{SOURCE_DIR}/{name}")
        (MIRROR / name).write_bytes(data)
        files[name] = hashlib.sha256(data).hexdigest()
    for stale in MIRROR.iterdir():
        if stale.name != MANIFEST.name and stale.name not in files:
            stale.unlink()
    MANIFEST.write_text(json.dumps({"docbank_commit": PINNED_COMMIT, "source": SOURCE_DIR, "files": files},
                                   indent=2, sort_keys=True) + "\n")


def manifest():
    return json.loads(MANIFEST.read_text())


def verify_mirror():
    """Problems with the mirror (a hand edit, a missing or extra file, a pin that moved); empty when sound."""
    recorded, problems = manifest(), []
    if recorded["docbank_commit"] != PINNED_COMMIT:
        problems.append("mirror was synced from " + recorded["docbank_commit"] + ", not the pin")
    present = {path.name for path in MIRROR.iterdir() if path.name != MANIFEST.name}
    for name in sorted(present ^ set(recorded["files"])):
        problems.append("file list differs from the manifest: " + name)
    for name, digest in recorded["files"].items():
        if name in present and hashlib.sha256((MIRROR / name).read_bytes()).hexdigest() != digest:
            problems.append("edited by hand: " + name)
    return problems


def verify_against_checkout(checkout):
    """Problems comparing the mirror with ``PINNED_COMMIT`` of a docbank checkout."""
    problems = []
    for name, digest in manifest()["files"].items():
        data = _git(checkout, "show", f"{PINNED_COMMIT}:{SOURCE_DIR}/{name}")
        if hashlib.sha256(data).hexdigest() != digest:
            problems.append("differs from docbank at the pin: " + name)
    return problems


def cases():
    """``[(name, markdown text, expected mapping)]`` for every golden rendition."""
    return [(path.name[:-3], path.read_text(encoding="utf-8"),
             json.loads(path.with_name(path.name[:-3] + ".expected.json").read_text(encoding="utf-8")))
            for path in sorted(MIRROR.glob("*.md"))]


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("sync", "verify"):
        raise SystemExit("usage: python -m tests.docbank_anchor_fixture sync|verify <docbank checkout>")
    if sys.argv[1] == "sync":
        sync(sys.argv[2])
    else:
        found = verify_mirror() + verify_against_checkout(sys.argv[2])
        print("\n".join(found) or "mirror equals docbank at the pinned commit")
        raise SystemExit(1 if found else 0)
