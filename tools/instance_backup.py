"""Portable whole-instance backup, verification and inspection (Kata t09t).

``tools.backups`` manages the snapshots inside each store. This command archives everything a
*searchable* instance needs, so a copy restored into a fresh toolkit checkout can rebuild its index
and pass the audits without the original host:

* **Stores.** Verified snapshots of the initialized authority stores (catalog, review events, claim
  corrections, agent learnings, document validity, answer cards) taken through each store's own ``backup`` and verification, and an online SQLite backup
  (``Connection.backup`` under the ledger writer lock, then ``PRAGMA integrity_check``) of the intake
  ledger. Live database, journal and lock files are never copied. The stores are captured before the
  files, so every file a catalog snapshot pins was already written when it was taken. The stores are
  captured one after another, not atomically; the manifest records each one's revision.
* **Retained files.** ``config/*.local.json`` and the selection manifest, the policy's markdown and
  original roots, ``human-dropbox/`` when present, the extractions home, ``<intake home>/findings`` and
  ``<intake home>/archives`` with their expanded ``members/``. ``--exclude-archive-members`` is an
  explicit opt-out that the manifest records and that makes ``archive_deletion_safe`` false while any
  member is missing. ``.venv*`` and ``__pycache__`` directories, credential files by well-known name
  (``.env*``, ``*.pem``, ``id_rsa`` ...), locks, partials, the derived index and the stores' own
  ``backups/`` directories are left out and counted in the manifest.

``create`` writes ``<output>.tar.gz``, ``<output>.tar.gz.sha256`` and a body-free
``<output>.manifest.json`` (all mode 0600), after reading the new archive back through ``verify``'s
checks. ``verify`` checks the tarball hash, every entry's name and type, every file's hash, the
embedded SQLite snapshots (``integrity_check``, identity, revision) and recomputes the readiness flags
from the archive; it reads the backup only and never touches an instance. ``inspect`` prints the
manifest. No source text appears in any output.

``searchable_restore_ready``: the catalog and review events are present, and the selection manifest's
documents, renditions and the retained files the catalog pins for the selected receipts are all in the
archive with the pinned hashes. ``archive_deletion_safe``: every extracted member of every expanded
archive is in the archive with its recorded hash, nothing relies on a pre-expanded folder outside the
instance, and no archive file was skipped.

Restore into a fresh toolkit checkout: extract (``tar -xzf``), ``context_index build``,
``initialize --relocate`` (the ledger is bound to its host path), ``store_audit``, ``integrity audit``.
"""
import argparse
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile
import zlib

from tools import durable, policy, stores
from tools.substrate.errors import BackupFailure

SCHEMA = "librarian-instance-backup/1"
SCHEMA_VAULT = "librarian-instance-backup/2"  # the originals a document bank holds are not archived (``vault``)
SCHEMAS = (SCHEMA, SCHEMA_VAULT)
META = ".instance-backup"
HEADER, FILES, MANIFEST = f"{META}/stores.json", f"{META}/files.jsonl", f"{META}/manifest.json"
CHUNK = 1024 * 1024
MAX_META_BYTES = 512 * 1024 * 1024
SECTIONS = ("stores", "instance", "config", "selection", "documents", "sources", "human-dropbox",
            "extractions", "findings", "archives")
LEDGER_APPLICATION_ID = 0x4C494E54  # the authority stores' identities come from ``tools.stores``
# Credential files by well-known name only: a source document called "tokens.md" is content, not a secret.
SECRET = re.compile(r"^(\.env(\..*)?|\.netrc|\.pgpass|id_(rsa|dsa|ecdsa|ed25519)|credentials\.json"
                    r"|.*\.(pem|p12|pfx))$", re.IGNORECASE)
ORDINARY, INTERNAL, CONTENT = "ordinary", "internal", "content"
ENVIRONMENT = re.compile(r"^(\.venv.*|__pycache__)$")
TRANSIENT = re.compile(r"(\.partial|\.lock|-wal|-shm|-journal)$")
UPLOAD_PARTIAL = re.compile(r"^\..+\.[0-9a-f]{32}\.partial$")
SHA256 = re.compile(r"[0-9a-f]{64}")
CARRIED = ("selected_documents", "missing_documents", "selected_renditions", "missing_renditions",
           "differing_renditions", "selected_pinned_files", "missing_pinned_files", "differing_pinned_files",
           "pinned_files", "pinned_files_missing", "archives", "archive_members", "missing_archive_members",
           "differing_archive_members", "unreadable_archive_manifests", "pre_expanded_members")


class InstanceBackupError(Exception):
    """A refusal; the message is a short body-free code."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _require(condition, code):
    if not condition:
        raise InstanceBackupError(code)


def _relative(root, path):
    return Path(path).relative_to(root).as_posix()


def _layout(root):
    try:
        roots = policy.validate_instance_roots(root)
        settings = policy.for_root(root)[0]
    except ValueError as error:  # policy refusals name no document text
        raise InstanceBackupError("instance-invalid: " + str(error)) from error
    try:
        selection = Path(policy.selection_path(root)).relative_to(root)
    except ValueError as error:
        raise InstanceBackupError("selection-manifest-outside-instance") from error
    home = roots["intake_home"]
    return {"selection_manifest": selection.as_posix(), "intake_home": home,
            "extractions": roots["extractions_home"], "archives": f"{home}/archives",
            "findings": f"{home}/findings", "markdown_roots": list(settings["markdown_roots"]),
            "original_roots": list(settings["original_roots"])}


# ------------------------------------------------------------------------------------------ stores


def _authority(root, sources, entries, store):
    module = store.load()
    database = module.locations(root)[1]
    if not database.exists():
        return
    snapshot = Path(module.backup(root)["snapshot"])
    state = store.verify(root)(snapshot)
    path = _relative(root, database)
    sources[path] = snapshot
    entries.append({"name": store.name, "kind": "authority", "path": path, "sha256": durable.sha256_file(snapshot),
                    "bytes": snapshot.stat().st_size, "application_id": store.application_id(),
                    "store_id": state["store_id"], "revision": state["revision"],
                    "records": state.get("records", state.get("events", state.get("entries"))), "state_token": state["state_token"]})


def _online_backup(connection, target):
    """SQLite's online backup of the open ledger connection into ``target`` (never a file copy)."""
    connection.backup(target)


def _snapshot_stores(root, staging):
    """``(entries, sources)``: one descriptor per store and the file to archive at each store path."""
    from tools.intake import store as ledger

    entries, sources = [], {}
    for store in stores.AUTHORITY:
        _authority(root, sources, entries, store)
    ledger_db = ledger.locations(root)[2]
    if ledger_db.exists():
        staged = Path(staging) / "intake.sqlite3"
        with ledger.locked(root) as connection, closing(sqlite3.connect(staged)) as target:
            _online_backup(connection, target)
        os.chmod(staged, 0o600)
        durable.fsync_file(staged)
        entry = {"name": "intake-ledger", "kind": "operational", "path": _relative(root, ledger_db),
                 "sha256": durable.sha256_file(staged), "bytes": staged.stat().st_size,
                 "application_id": LEDGER_APPLICATION_ID, "revision": None,
                 "store_id": None, "records": None, "state_token": None}
        entry["records"] = _check_embedded(staged, entry)
        sources[entry["path"]] = staged
        entries.append(entry)
    return entries, sources


def _check_embedded(path, entry):
    """Integrity, identity and state of one extracted store snapshot against its descriptor; returns its size."""
    try:
        return _inspect_store(path, entry)
    except sqlite3.Error as error:
        raise InstanceBackupError("store-integrity") from error


def _inspect_store(path, entry):
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as connection:
        _require(connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "store-integrity")
        _require(connection.execute("PRAGMA application_id").fetchone()[0] == entry["application_id"],
                 "store-identity")
        if entry["kind"] != "authority":
            _require(not connection.execute("PRAGMA foreign_key_check").fetchall(), "store-integrity")
            count = connection.execute("SELECT count(*) FROM requests").fetchone()[0]
            _require(entry["records"] in (None, count), "store-state")
            return count
        stored = connection.execute("SELECT value FROM metadata WHERE key='store_id'").fetchone()
        _require(stored is not None and stored[0] == entry["store_id"], "store-identity")
        query = ("SELECT COALESCE(MAX(revision),0) FROM revisions" if entry["name"] == "catalog"
                 else "SELECT count(*) FROM batches")
        _require(connection.execute(query).fetchone()[0] == entry["revision"], "store-state")
        return entry["records"]


def _check_pins(path, files, receipts):
    """Compare the catalog snapshot's pinned retained files with the archive's files.

    Returns ``(pinned, missing, selected, selected_missing, selected_differing)``; ``selected`` counts the
    pins of the receipts a selection names (originals, extractions and sidecars of those receipts).
    """
    pinned = missing = selected = selected_missing = selected_differing = 0
    query = ("SELECT json_extract(v.payload,'$.data.path'), json_extract(v.payload,'$.data.sha256'), "
             "json_extract(v.payload,'$.data.bytes'), json_extract(v.payload,'$.data.receipt_id') "
             "FROM current_records c JOIN versions v ON v.revision=c.revision AND v.ordinal=c.ordinal "
             "WHERE json_extract(v.payload,'$.kind')='artifact' "
             "AND json_extract(v.payload,'$.data.presence')='present' "
             "AND json_extract(v.payload,'$.data.path') IS NOT NULL "
             "AND json_extract(v.payload,'$.data.sha256') IS NOT NULL")
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as connection:
        for name, sha256, size, receipt in connection.execute(query):
            held = files.get(name)
            pinned += 1
            missing += held is None
            if receipt in receipts:
                selected += 1
                selected_missing += held is None
                selected_differing += held is not None and (held[0] != sha256 or size not in (None, held[1]))
    return pinned, missing, selected, selected_missing, selected_differing


# ------------------------------------------------------------------------------------------ create


class _Reader:
    """A file object that hashes what is read from it, so the tar holds exactly the bytes hashed."""

    def __init__(self, stream, capture):
        self.stream, self.capture = stream, capture
        self.digest, self.size = hashlib.sha256(), 0

    def read(self, size=-1):
        data = self.stream.read(size)
        self.digest.update(data)
        self.size += len(data)
        if self.capture is not None:
            self.capture.extend(data)
        return data


class _Collected:
    """What one pass over the archive learns for the readiness check; shared by ``create`` and ``verify``."""

    def __init__(self, layout):
        self.layout = layout
        self.files = {}
        self.selection = None
        self.expansions = {}

    def wants(self, name):
        return name == self.layout["selection_manifest"] or _expansion(self.layout["archives"], name)

    def keep(self, name, data):
        if name == self.layout["selection_manifest"]:
            self.selection = data
        else:
            self.expansions[_expansion(self.layout["archives"], name)] = _summarize(data)


def _expansion(archives, name):
    """The archive directory when ``name`` is ``<archives>/<sha256>/manifest.json``, else None."""
    prefix = archives + "/"
    parts = name[len(prefix):].split("/") if name.startswith(prefix) else ()
    return parts[0] if len(parts) == 2 and parts[1] == "manifest.json" and SHA256.fullmatch(parts[0]) else None


def _summarize(data):
    """``(status, extracted members, pre-expanded count)`` of an expansion manifest, or None if unusable."""
    try:
        manifest = json.loads(data.decode("utf-8"))
        status, members = manifest["status"], manifest["members"]
        archive = manifest["archive"]["sha256"]
        extracted = [(m["path"], m["sha256"], m["bytes"]) for m in members if m["disposition"] == "extracted"]
        return archive, status, extracted, sum(1 for m in members if m["disposition"] == "pre-expanded")
    except (UnicodeError, ValueError, KeyError, TypeError, AttributeError):
        return None


class _Writer:
    """Streams the tarball and gathers the facts the manifest needs in the same single read of each file."""

    def __init__(self, root, layout, tar, listing, vault=None):
        self.root, self.layout, self.tar = root, layout, tar
        self.vault = {entry["path"]: entry for entry in (vault or {}).get("files", ())}
        self.collected = _Collected(layout)
        self.directories = set()
        self.counts = {name: {"files": 0, "directories": 0, "bytes": 0} for name in SECTIONS}
        self.excluded = {"secret_files": 0, "environment_directories": 0, "transient_entries": 0,
                         "symlinks": 0, "archive_symlinks": 0, "other_entries": 0,
                         "archive_member_files": 0, "archive_member_bytes": 0}
        if vault is not None:  # counted from the descriptor, not the traversal: the vault holds them either way
            summary = vault_summary(vault)
            self.excluded.update(vault_files=summary["files"], vault_bytes=summary["bytes"])
        self.listing = listing

    @staticmethod
    def _info(name, kind, mode, size=0, mtime=None):
        info = tarfile.TarInfo(name)
        info.type, info.mode, info.size = kind, mode, size
        info.mtime = int(mtime if mtime is not None else datetime.now(timezone.utc).timestamp())
        return info

    def directory(self, relative, section=None, mtime=None):
        parts = relative.split("/")
        for depth in range(1, len(parts) + 1):
            name = "/".join(parts[:depth])
            if name not in self.directories:
                self.directories.add(name)
                self.tar.addfile(self._info(name, tarfile.DIRTYPE, 0o700, mtime=mtime))
                if section is not None and depth == len(parts):
                    self.counts[section]["directories"] += 1

    def file(self, source, relative, section):
        """Add the regular file ``source`` as ``relative``; its hash is taken from the bytes archived."""
        if relative in self.collected.files:  # one tar entry per path, whichever traversal reaches it first
            return
        if relative in self.vault:  # the vault holds these bytes; the backup names them and does not copy them
            return
        if "/" in relative:
            self.directory(relative.rsplit("/", 1)[0])
        capture = bytearray() if self.collected.wants(relative) else None
        with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            before = os.fstat(stream.fileno())
            _require(stat.S_ISREG(before.st_mode), "not-a-regular-file")
            reader = _Reader(stream, capture)
            try:
                self.tar.addfile(self._info(relative, tarfile.REGTYPE, 0o600, before.st_size, before.st_mtime),
                                 reader)
            except (OSError, tarfile.TarError) as error:
                raise InstanceBackupError("changed-during-backup") from error
            after = os.fstat(stream.fileno())
        _require((before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
                 and reader.size == before.st_size, "changed-during-backup")
        digest = reader.digest.hexdigest()
        self.collected.files[relative] = (digest, reader.size)
        counts = self.counts[section]
        counts["files"] += 1
        counts["bytes"] += reader.size
        self.listing.write((json.dumps({"path": relative, "section": section, "sha256": digest,
                                        "bytes": reader.size}, sort_keys=True) + "\n").encode())
        if capture is not None:
            self.collected.keep(relative, bytes(capture))

    def tree(self, relative, section, mode, skip=None):
        """Archive the directory ``relative`` (absent is fine); links and special files are counted, not followed.

        ``mode`` is ``ORDINARY`` (operator trees: environment directories, upload partials and credential
        files are left out), ``INTERNAL`` (instance storage: partials, locks and journals are left out) or
        ``CONTENT`` (expanded archive members: everything but links and special files, since a member is
        source content whatever its name).
        """
        try:
            info = os.lstat(self.root / relative)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(info.st_mode):
            return self.link(relative)
        _require(stat.S_ISDIR(info.st_mode), "not-a-directory")
        self.directory(relative, section, info.st_mtime)
        self._walk(relative, section, mode, skip or {})

    def link(self, relative):
        self.excluded["symlinks"] += 1
        archives = self.layout["archives"]
        if relative == archives or relative.startswith(archives + "/"):
            self.excluded["archive_symlinks"] += 1

    def _walk(self, relative, section, mode, skip):
        with os.scandir(self.root / relative) as listing:
            entries = sorted(listing, key=lambda item: item.name)
        for entry in entries:
            name = f"{relative}/{entry.name}"
            info = entry.stat(follow_symlinks=False)
            if name in skip:
                if skip[name] == "members" and stat.S_ISDIR(info.st_mode):
                    self._count_members(name)
                elif skip[name] == "transient":
                    self.excluded["transient_entries"] += 1
            elif stat.S_ISLNK(info.st_mode):
                self.link(name)
            elif stat.S_ISDIR(info.st_mode):
                if mode == ORDINARY and ENVIRONMENT.match(entry.name):
                    self.excluded["environment_directories"] += 1
                elif mode == INTERNAL and entry.name.startswith(".partial-"):
                    self.excluded["transient_entries"] += 1
                else:
                    self.directory(name, section, info.st_mtime)
                    inner = CONTENT if self._is_members(name) else mode
                    self._walk(name, section, inner, skip)
            elif not stat.S_ISREG(info.st_mode):
                self.excluded["other_entries"] += 1
            elif (mode == ORDINARY and UPLOAD_PARTIAL.search(entry.name)) or (
                    mode == INTERNAL and TRANSIENT.search(entry.name)):
                self.excluded["transient_entries"] += 1
            elif mode == ORDINARY and SECRET.match(entry.name):
                self.excluded["secret_files"] += 1
            else:
                self.file(entry.path, name, section)

    def _is_members(self, name):
        archives = self.layout["archives"] + "/"
        parts = name[len(archives):].split("/") if name.startswith(archives) else ()
        return len(parts) == 2 and parts[1] == "members" and SHA256.fullmatch(parts[0]) is not None

    def _count_members(self, relative):
        for directory, _, names in os.walk(self.root / relative):
            for name in names:
                self.excluded["archive_member_files"] += 1
                self.excluded["archive_member_bytes"] += os.lstat(os.path.join(directory, name)).st_size

    def archives(self, exclude_members):
        """The archive store; with ``exclude_members`` every expansion's ``members/`` is left out and counted."""
        top = self.layout["archives"]
        if not exclude_members:
            self.tree(top, "archives", INTERNAL)
            return
        try:
            info = os.lstat(self.root / top)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(info.st_mode):
            self.link(top)
            return
        self.directory(top, "archives", info.st_mtime)
        with os.scandir(self.root / top) as listing:
            names = sorted(item.name for item in listing if SHA256.fullmatch(item.name))
        self._walk(top, "archives", INTERNAL, {f"{top}/{name}/members": "members" for name in names})


def _assess(layout, stores, collected, catalog_path, excluded, exclude_members, vault=None):
    """Readiness flags and the body-free facts behind them; ``create`` and ``verify`` share this.

    A file the vault holds counts as present with the hash the catalog pins (``_check_vault`` proved the pin),
    so the backup is ready only together with the vault part, which ``readiness.vault_required`` says."""
    files = {**collected.files, **{e["path"]: (e["sha256"], e["bytes"]) for e in (vault or {}).get("files", ())}}
    names = {entry["name"] for entry in stores}
    facts = dict.fromkeys(CARRIED, 0)
    searchable = [f"{name}-store-missing" for name in ("catalog", "review-events") if name not in names]
    chosen = _selection(collected.selection)
    if chosen is None:
        searchable.append("selection-manifest-missing" if collected.selection is None
                          else "selection-manifest-invalid")
        receipts = set()
    else:
        documents, renditions, receipts = chosen
        facts["selected_documents"], facts["selected_renditions"] = len(documents), len(renditions)
        facts["missing_documents"] = sum(1 for path in documents if path not in files)
        for path, sha256, _ in renditions:
            facts["missing_renditions"] += path not in files
            facts["differing_renditions"] += path in files and files[path][0] != sha256
    if catalog_path is not None:
        (facts["pinned_files"], facts["pinned_files_missing"], facts["selected_pinned_files"],
         facts["missing_pinned_files"], facts["differing_pinned_files"]) = _check_pins(
            catalog_path, files, receipts)
    searchable += [code for key, code in (("missing_documents", "selected-document-missing"),
                                          ("missing_renditions", "selected-extraction-missing"),
                                          ("differing_renditions", "selected-extraction-differs"),
                                          ("missing_pinned_files", "selected-retained-file-missing"),
                                          ("differing_pinned_files", "selected-retained-file-differs"))
                   if facts[key]]
    for directory, summary in sorted(collected.expansions.items()):
        facts["archives"] += 1
        if summary is None or summary[0] != directory:
            facts["unreadable_archive_manifests"] += 1
            continue
        _, status, extracted, pre_expanded = summary
        facts["pre_expanded_members"] += pre_expanded
        if status == "refused":
            continue
        for path, sha256, size in extracted:
            held = files.get(f"{layout['archives']}/{directory}/members/{path}")
            facts["archive_members"] += 1
            facts["missing_archive_members"] += held is None
            facts["differing_archive_members"] += held is not None and held != (sha256, size)
    unsafe = [code for key, code in (
        ("unreadable_archive_manifests", "archive-manifest-unreadable"),
        ("pre_expanded_members", "archive-members-outside-instance"),
        ("missing_archive_members", "archive-members-excluded" if exclude_members else "archive-members-missing"),
        ("differing_archive_members", "archive-members-differ")) if facts[key]]
    if excluded["archive_symlinks"]:
        unsafe.append("archive-symlinks-skipped")
    if vault is not None:
        facts["vault_required"] = True
    return {"searchable_restore_ready": not searchable, "archive_deletion_safe": not unsafe,
            "readiness": {"searchable_blockers": searchable, "archive_deletion_blockers": unsafe, **facts}}


def _selection(data):
    """``(documents, renditions, receipts)`` of a selection manifest, or None when it is unusable."""
    if data is None:
        return None
    try:
        value = json.loads(data.decode("utf-8"))
        documents = [item["path"] for item in value.get("documents", [])]
        renditions = [(item["path"], item["sha256"], item["receipt_id"]) for item in value.get("renditions", [])]
    except (UnicodeError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if not all(isinstance(path, str) for path in documents) or not all(
            all(isinstance(part, str) for part in item) for item in renditions):
        return None
    return documents, renditions, {item[2] for item in renditions}


def _output_paths(prefix):
    prefix = Path(prefix)
    name = prefix.name
    for suffix in (".tar.gz.sha256", ".tar.gz", ".manifest.json"):
        if name.endswith(suffix):
            name = name[:-len(suffix)]
    _require(name not in ("", ".", ".."), "invalid-output")
    base = prefix.with_name(name).absolute()
    return tuple(base.with_name(name + suffix) for suffix in (".tar.gz", ".tar.gz.sha256", ".manifest.json"))


def _write_new(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def check_output(root, output):
    """``(root, (tarball, checksum, sidecar))`` when ``output`` may be written for the instance at ``root``; a
    refusal otherwise. Nothing is created."""
    root = Path(policy._no_symlinks(root))
    paths = _output_paths(output)
    parent = paths[0].parent
    _require(parent.is_dir() and not any(p.is_symlink() for p in (parent, *parent.parents)), "unsafe-output")
    _require(not parent.resolve().is_relative_to(root.resolve()), "output-inside-instance")
    _require(not any(os.path.lexists(path) for path in paths), "output-exists")
    return root, paths


def create(root, output, *, exclude_archive_members=False, vault=None):
    """Write a verified, portable backup of the instance at ``root``; returns the manifest.

    ``vault`` (``tools.substrate.docbank_backup`` only) is ``{"backend": ..., "files": [{path, sha256, bytes,
    artifact_id, backend_version_id}]}``: originals a document bank holds. They are named in the backup, not copied
    (schema ``/2``); without it the backup is exactly what it always was."""
    root, (tarball, checksum, sidecar) = check_output(root, output)
    parent = tarball.parent
    layout = _layout(root)
    staging = Path(tempfile.mkdtemp(prefix=".instance-backup-", dir=parent))
    partial = staging / "backup.tar.gz"
    try:
        stores, sources = _snapshot_stores(root, staging)
        _require(stores, "no-initialized-stores")
        manifest = _archive(root, layout, stores, sources, staging, partial, exclude_archive_members, vault)
        # The backup must pass the same checks a later ``verify`` applies before it is published.
        _require(_scan(partial, staging) == manifest, "self-verification-failed")
        digest = durable.sha256_file(partial)
        manifest["tarball"] = {"name": tarball.name, "bytes": partial.stat().st_size, "sha256": digest}
        published = []
        try:
            # ``link`` never replaces: a competing create of the same prefix fails here and leaves the
            # first backup's three files untouched (``_write_new`` is exclusive for the other two).
            try:
                os.link(partial, tarball)
            except FileExistsError as error:
                raise InstanceBackupError("output-exists") from error
            published.append(tarball)
            _write_new(checksum, f"{digest}  {tarball.name}\n".encode())
            published.append(checksum)
            _write_new(sidecar, (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode())
            durable.fsync_directory(parent)
        except BaseException as error:
            if not (isinstance(error, InstanceBackupError) and error.code == "output-exists" and not published):
                for path in published:
                    path.unlink(missing_ok=True)
            raise
        return manifest
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _archive(root, layout, stores, sources, staging, partial, exclude_members, vault=None):
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as stream, ExitStack() as stack:
        with tarfile.open(fileobj=stream, mode="w:gz", format=tarfile.PAX_FORMAT, compresslevel=6) as tar:
            listing_path = Path(staging) / "files.jsonl"
            listing = stack.enter_context(open(listing_path, "wb"))
            writer = _Writer(root, layout, tar, listing, vault)
            writer.directory(META)
            header = {"schema": SCHEMA if vault is None else SCHEMA_VAULT, "layout": layout, "stores": stores}
            if vault is not None:
                header["vault"] = vault
            _add_bytes(tar, HEADER, (json.dumps(header, indent=2, sort_keys=True) + "\n").encode())
            for entry in stores:
                writer.file(sources[entry["path"]], entry["path"], "stores")
                _require(writer.collected.files[entry["path"]][0] == entry["sha256"], "snapshot-changed")
            binding = ".local/instance.json"
            if (root / binding).is_file() and not (root / binding).is_symlink():
                writer.file(root / binding, binding, "instance")
            _config(writer, root, layout)
            # Storage and the selection manifest have their own traversals (and rules); a content root
            # that contains them must not archive them a second time under the looser ordinary rules.
            dedicated = {layout[key]: "dedicated" for key in ("extractions", "findings", "archives",
                                                              "selection_manifest")}
            for name in layout["markdown_roots"]:
                writer.tree(name, "documents", ORDINARY, skip=dedicated)
            for name in layout["original_roots"]:
                writer.tree(name, "sources", ORDINARY, skip=dedicated)
            writer.tree("human-dropbox", "human-dropbox", ORDINARY, skip=dedicated)
            writer.tree(layout["extractions"], "extractions", INTERNAL,
                        skip={f"{layout['extractions']}/work": "transient"})
            writer.tree(layout["findings"], "findings", INTERNAL)
            writer.archives(exclude_members)
            listing.close()
            with open(listing_path, "rb") as stored:
                info = tarfile.TarInfo(FILES)
                info.size, info.mode, info.mtime = listing_path.stat().st_size, 0o600, int(
                    datetime.now(timezone.utc).timestamp())
                tar.addfile(info, stored)
            catalog = next((sources[e["path"]] for e in stores if e["name"] == "catalog"), None)
            manifest = _manifest(layout, stores, writer, exclude_members,
                                 _assess(layout, stores, writer.collected, catalog, writer.excluded,
                                         exclude_members, vault), vault)
            _add_bytes(tar, MANIFEST, (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode())
        stream.flush()
        os.fsync(stream.fileno())
    return manifest


def _add_bytes(tar, name, data):
    info = tarfile.TarInfo(name)
    info.size, info.mode, info.mtime = len(data), 0o600, int(datetime.now(timezone.utc).timestamp())
    tar.addfile(info, io.BytesIO(data))


def _config(writer, root, layout):
    config = root / "config"
    if config.is_dir() and not config.is_symlink():
        for name in sorted(item.name for item in os.scandir(config)):
            path = config / name
            if not name.endswith(".local.json"):
                continue
            if path.is_symlink():
                writer.link(f"config/{name}")
            elif path.is_file() and SECRET.match(name):
                writer.excluded["secret_files"] += 1
            elif path.is_file():
                writer.file(path, f"config/{name}", "config")
    selection = layout["selection_manifest"]
    if selection not in writer.collected.files and (root / selection).is_file() \
            and not (root / selection).is_symlink():
        writer.file(root / selection, selection, "selection")


def vault_summary(vault):
    """The body-free part of a ``vault`` descriptor that manifests and reports carry (no file names)."""
    return {**{key: value for key, value in vault.items() if key != "files"},
            "files": len(vault["files"]), "bytes": sum(entry["bytes"] for entry in vault["files"])}


def _manifest(layout, stores, writer, exclude_members, assessment, vault=None):
    sections = {name: dict(writer.counts[name]) for name in SECTIONS}
    return {
        "schema": SCHEMA if vault is None else SCHEMA_VAULT,
        **({} if vault is None else {"vault": vault_summary(vault)}),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "layout": layout, "stores": stores, "options": {"exclude_archive_members": bool(exclude_members)},
        "sections": sections,
        "excluded": {**writer.excluded, "store_backup_directories": True, "derived_index": True},
        "totals": {"files": sum(c["files"] for c in sections.values()),
                   "directories": sum(c["directories"] for c in sections.values()),
                   "bytes": sum(c["bytes"] for c in sections.values())},
        **assessment,
    }


# ------------------------------------------------------------------------------------------ verify


def _check_entry(info):
    name = info.name
    _require(name and not name.startswith("/") and "\\" not in name and "\0" not in name
             and all(part not in ("", ".", "..") for part in name.split("/")), "unsafe-entry-name")
    _require(info.isfile() or info.isdir(), "unexpected-entry-type")
    _require(info.mode & 0o7077 == 0 and not info.pax_headers.get("linkpath"), "unsafe-entry-mode")


def _slurp(tar, info):
    _require(info.size <= MAX_META_BYTES, "entry-too-large")
    data = tar.extractfile(info).read()
    _require(len(data) == info.size, "entry-truncated")
    return data


def _hash_member(tar, info, capture, target):
    stream = tar.extractfile(info)
    digest, size = hashlib.sha256(), 0
    with ExitStack() as stack:
        sink = stack.enter_context(open(target, "wb")) if target is not None else None
        while chunk := stream.read(CHUNK):
            size += len(chunk)
            _require(size <= info.size, "entry-truncated")
            digest.update(chunk)
            if capture is not None:
                _require(size <= MAX_META_BYTES, "entry-too-large")
                capture.extend(chunk)
            if sink is not None:
                sink.write(chunk)
    _require(size == info.size, "entry-truncated")
    return digest.hexdigest(), size


def _scan(tarball, scratch):
    """One streaming pass over the tarball; every check; returns the embedded manifest it vouches for."""
    header = manifest = layout = collected = None
    stores, extracted, names, listing = {}, {}, set(), None
    with open(tarball, "rb") as raw, tarfile.open(fileobj=raw, mode="r|gz") as tar:
        for position, info in enumerate(tar):
            _check_entry(info)
            _require(info.name not in names and manifest is None, "duplicate-or-trailing-entry")
            names.add(info.name)
            if position == 0:
                _require(info.isdir() and info.name == META, "layout-header-missing")
            elif position == 1:
                _require(info.isfile() and info.name == HEADER, "layout-header-missing")
                header = json.loads(_slurp(tar, info))
                _require(header.get("schema") in SCHEMAS and ("vault" in header) == (header["schema"] == SCHEMA_VAULT),
                         "unsupported-schema")
                layout, collected = header["layout"], _Collected(header["layout"])
                stores = {entry["path"]: entry for entry in header["stores"]}
            elif info.isdir():
                continue
            elif info.name == FILES:
                listing = {}
                for line in _slurp(tar, info).splitlines():
                    entry = json.loads(line)
                    _require(entry["section"] in SECTIONS and entry["path"] not in listing, "listing-invalid")
                    listing[entry["path"]] = (entry["sha256"], entry["bytes"])
            elif info.name == MANIFEST:
                _require(listing is not None, "manifest-misplaced")
                manifest = json.loads(_slurp(tar, info))
            else:
                _require(listing is None and not info.name.startswith(META + "/"), "unexpected-entry")
                capture = bytearray() if collected.wants(info.name) else None
                target = None
                if info.name in stores:
                    target = Path(scratch) / f"store-{len(extracted)}.sqlite3"
                    extracted[info.name] = target
                collected.files[info.name] = _hash_member(tar, info, capture, target)
                if capture is not None:
                    collected.keep(info.name, bytes(capture))
    _require(manifest is not None and listing is not None, "layout-incomplete")
    _require(listing == collected.files, "listing-mismatch")
    _require(manifest.get("layout") == layout and manifest.get("stores") == header["stores"]
             and manifest.get("vault") == (vault_summary(header["vault"]) if "vault" in header else None)
             and manifest.get("schema") == header["schema"], "header-mismatch")
    for path, entry in stores.items():
        _require(path in extracted and collected.files[path] == (entry["sha256"], entry["bytes"]),
                 "store-snapshot-mismatch")
        _check_embedded(extracted[path], entry)
    catalog = next((extracted[path] for path, entry in stores.items() if entry["name"] == "catalog"), None)
    exclude_members = bool(manifest["options"]["exclude_archive_members"])
    vault = header.get("vault")
    if vault is not None:
        _check_vault(catalog, vault)
        _require(not {entry["path"] for entry in vault["files"]} & set(collected.files), "vault-duplicate")
    assessment = _assess(layout, header["stores"], collected, catalog, manifest["excluded"], exclude_members, vault)
    for key in ("searchable_restore_ready", "archive_deletion_safe", "readiness"):
        _require(manifest.get(key) == assessment[key], "readiness-flag-mismatch")
    return manifest


def _check_vault(catalog_path, vault):
    """Every file the vault holds is pinned by the catalog snapshot with the same hash and size and bound to the
    named bank version (an original of the ``docbank`` identity map). Nothing here reads the bank."""
    _require(catalog_path is not None and isinstance(vault.get("files"), list) and vault.get("backend"),
             "vault-invalid")
    query = ("SELECT 1 FROM current_records c JOIN versions v ON v.revision=c.revision AND v.ordinal=c.ordinal "
             "WHERE c.record_id=? AND json_extract(v.payload,'$.kind')='artifact' "
             "AND json_extract(v.payload,'$.data.presence')='present' AND json_extract(v.payload,'$.data.path')=? "
             "AND json_extract(v.payload,'$.data.sha256')=? "
             "AND COALESCE(json_extract(v.payload,'$.data.bytes'), ?)=?")
    bound = ("SELECT 1 FROM substrate_identity_map WHERE backend_kind=? AND artifact_id=? AND rendition_path IS NULL "
             "AND backend_version_id=? AND backend_blob_sha256=?")
    try:
        with closing(sqlite3.connect(Path(catalog_path).as_uri() + "?mode=ro", uri=True)) as connection:
            for entry in vault["files"]:
                name = entry["path"]
                _require(isinstance(name, str) and all(part not in ("", ".", "..") for part in name.split("/"))
                         and not name.startswith("/") and "\\" not in name and "\0" not in name, "vault-invalid")
                _require(connection.execute(query, (entry["artifact_id"], name, entry["sha256"], entry["bytes"],
                                                    entry["bytes"])).fetchone() is not None, "vault-pin-mismatch")
                _require(connection.execute(bound, (vault["backend"], entry["artifact_id"], entry["backend_version_id"],
                                                    entry["sha256"])).fetchone() is not None, "vault-binding-missing")
    except (sqlite3.Error, KeyError, TypeError, AttributeError) as error:
        raise InstanceBackupError("vault-invalid") from error


def _sidecars(tarball, checksum, sidecar):
    for path in (tarball, checksum, sidecar):
        _require(os.path.lexists(path) and stat.S_ISREG(os.lstat(path).st_mode), "backup-file-missing")
    try:
        recorded = checksum.read_text(encoding="utf-8").split()
        outer = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise InstanceBackupError("manifest-invalid") from error
    _require(len(recorded) == 2 and SHA256.fullmatch(recorded[0]) is not None and recorded[1] == tarball.name,
             "checksum-file-invalid")
    _require(isinstance(outer, dict) and outer.get("schema") in SCHEMAS and isinstance(outer.get("tarball"), dict),
             "manifest-invalid")
    return recorded[0], outer


def verify(prefix, *, workdir=None):
    """Verify a backup without touching any instance; raises ``InstanceBackupError`` on any defect."""
    tarball, checksum, sidecar = _output_paths(prefix)
    recorded, outer = _sidecars(tarball, checksum, sidecar)
    actual = durable.sha256_file(tarball)
    _require(actual == recorded, "tarball-hash-mismatch")
    _require(outer["tarball"] == {"name": tarball.name, "bytes": tarball.stat().st_size, "sha256": actual},
             "manifest-tarball-mismatch")
    scratch = Path(tempfile.mkdtemp(prefix=".instance-backup-verify-", dir=workdir))
    try:
        embedded = _scan(tarball, scratch)
    except (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile) as error:
        raise InstanceBackupError("tarball-unreadable") from error
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    _require({k: v for k, v in outer.items() if k != "tarball"} == embedded, "manifest-mismatch")
    return {"command": "verify", "ok": True, "tarball": outer["tarball"], "totals": embedded["totals"],
            "stores": [{key: entry[key] for key in ("name", "kind", "revision", "records")}
                       for entry in embedded["stores"]],
            **({"vault": embedded["vault"]} if "vault" in embedded else {}),
            "options": embedded["options"], "searchable_restore_ready": embedded["searchable_restore_ready"],
            "archive_deletion_safe": embedded["archive_deletion_safe"], "readiness": embedded["readiness"]}


def inspect(prefix):
    """The body-free manifest of a backup, read from its sidecar; nothing is hashed or extracted."""
    tarball, checksum, sidecar = _output_paths(prefix)
    recorded, outer = _sidecars(tarball, checksum, sidecar)
    _require(outer["tarball"].get("sha256") == recorded, "manifest-tarball-mismatch")
    return {"command": "inspect", "verified": False,
            "note": "Read from the manifest sidecar only; run verify to check the tarball.", **outer}


# ------------------------------------------------------------------------------------------ command line


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("create", help="Write <output>.tar.gz, .tar.gz.sha256 and .manifest.json")
    make.add_argument("--output", type=Path, required=True, help="Output prefix, outside the instance")
    make.add_argument("--exclude-archive-members", action="store_true",
                      help="Leave out expanded archive members (recorded; archive_deletion_safe turns false)")
    check = commands.add_parser("verify", help="Verify a backup without touching any instance")
    check.add_argument("backup", type=Path, help="The output prefix or its .tar.gz path")
    check.add_argument("--workdir", type=Path, help="Existing private directory for extracted snapshots")
    check.add_argument("--require-searchable", action="store_true", help="Exit 1 unless searchable_restore_ready")
    check.add_argument("--require-archive-deletion-safe", action="store_true",
                       help="Exit 1 unless archive_deletion_safe")
    show = commands.add_parser("inspect", help="Print a backup's manifest")
    show.add_argument("backup", type=Path)
    args = parser.parse_args(argv)
    try:
        from tools.substrate import registry
        name = registry.configured("backup", args.root)
        backend = registry.backup(name, root=args.root) if name != "local" else registry.backup("local")
        if args.command == "create":
            result = {"command": "create", **backend.create(args.root, args.output,
                                                            exclude_archive_members=args.exclude_archive_members)}
            status = 0
        elif args.command == "verify":
            result = backend.verify(args.backup, workdir=args.workdir)
            status = int(bool(args.require_searchable and not result["searchable_restore_ready"]
                              or args.require_archive_deletion_safe and not result["archive_deletion_safe"]))
        else:
            result, status = backend.inspect(args.backup), 0
    except (InstanceBackupError, BackupFailure) as error:
        print(f"instance-backup: {error.code}", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
        print("instance-backup: " + (str(error) if type(error).__module__.startswith("tools.")
                                     else type(error).__name__), file=sys.stderr)
        return 1
    sys.stdout.write(json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n")
    return status


if __name__ == "__main__":
    sys.exit(main())
