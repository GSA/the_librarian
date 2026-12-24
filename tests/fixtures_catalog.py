"""Synthetic catalog and inbox fixtures shared by the test suite.

Non-identifying, deterministic data only. ``registration`` and ``seed`` build upload-shaped catalog
registrations (``seed`` writes revisions exactly as ``catalog_store.submit`` does but skips per-write validation, so
large catalogs build quickly); ``fixture`` writes distinct small markdown files into an inbox.
"""
from contextlib import closing
import hashlib


def registration(n):
    sha = hashlib.sha256(f"bench:{n}".encode()).hexdigest()
    prov = [{"path": f"originals/uploads/s{n}/sidecar.json", "sha256": sha, "line_start": None, "line_end": None}]
    base = f"originals/uploads/s{n}"
    artifact = {"id": f"A-upload-{n}-original", "kind": "artifact", "data": {
        "path": f"{base}/note.md", "parent_id": None, "receipt_id": f"D{n}", "role": "original",
        "audience": "source", "coverage": "pending-extraction", "reason": "Synthetic.", "presence": "present",
        "sha256": sha, "hash_basis": "observed", "bytes": 100, "extraction": "pending",
        "handling_refs": [], "provenance": prov}}
    meta = {"id": f"A-upload-{n}-submission", "kind": "artifact", "data": {
        "path": f"{base}/sidecar.json", "parent_id": artifact["id"], "receipt_id": f"D{n}",
        "role": "preserved-metadata", "audience": "agent", "coverage": "excluded", "reason": "Synthetic.",
        "presence": "present", "sha256": sha, "hash_basis": "observed", "bytes": 50,
        "extraction": "not-required", "handling_refs": [], "provenance": []}}
    return [{"id": f"S{n}", "kind": "source", "data": {"category": "artifact", "provenance": prov}},
            {"id": f"D{n}", "kind": "receipt", "data": {
                "source_ids": [f"S{n}"], "artifact_id": artifact["id"], "provenance": prov}},
            artifact, meta]


def seed(root, count, records_for=registration):
    """Append ``count`` registrations as ``count`` revisions without per-write validation.

    ``records_for(n)`` returns registration ``n``'s records (default: an upload-shaped registration)."""
    from tools.catalog import catalog_store as cs
    from tools.catalog.contracts import canonical, fingerprint, now
    home, db, _ = cs.locations(root)
    with closing(cs.connect(db, write=True)) as connection:
        connection.execute("BEGIN")
        state = cs.inspect(connection)[0]
        revision, previous = state["revision"], state["head_hash"]
        for n in range(count):
            records = records_for(n)
            revision += 1
            batch = {"revision": revision, "request_id": f"seed-{n}", "actor": "bench", "reason": "seed",
                     "committed_at": now(),
                     "input_hash": fingerprint({"actor": "bench", "reason": "seed", "records": records}),
                     "record_count": len(records), "previous_hash": previous}
            batch["revision_hash"] = previous = fingerprint(batch)
            connection.execute("INSERT INTO revisions VALUES (?,?,?,?,?,?,?,?,?)", tuple(batch.values()))
            for ordinal, record in enumerate(records):
                connection.execute("INSERT INTO versions VALUES (?,?,?,?,?)",
                                   (revision, ordinal, record["id"], canonical(record), fingerprint(record)))
                connection.execute("INSERT INTO current_records VALUES (?,?,?)", (record["id"], revision, ordinal))
        connection.execute("COMMIT")
        cs.seal(db)


def fixture(inbox, count, seed="bench", padding=0, mixed=False):
    """Deterministic distinct small markdown files; no real or identifying content.

    ``padding`` adds that many filler lines (about 70 bytes each) to every file. ``mixed`` turns one
    file in six into a MIME HTML document and one in six into a Gemini-style transcript, so the
    format readers run as well as the plain-text path; ``mixed="mime"`` makes every file MIME HTML.
    """
    for number in range(count):
        digest = hashlib.sha256(f"{seed}:{number}".encode()).hexdigest()
        path = inbox / f"group-{number % 10}" / f"note-{number:06d}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        body = f"# Synthetic note {number}\n\n" + "".join(
            f"Line {i} {digest[i:i + 16]}\n" for i in range(12)) + "".join(
            f"Filler {i} {digest[i % 48:i % 48 + 16]} {'x' * 40}\n" for i in range(padding))
        if mixed == "mime" or mixed and number % 6 == 1:
            html = "".join(f"<p class=3D\"x\">{line}</p>\r\n" for line in body.replace("=", "").splitlines())
            path = path.with_suffix(".doc")
            body = ("MIME-Version: 1.0\r\nContent-Type: multipart/related; boundary=\"----=_Part_1\"\r\n\r\n"
                    "------=_Part_1\r\nContent-Type: text/html; charset=utf-8\r\n"
                    "Content-Transfer-Encoding: quoted-printable\r\n\r\n"
                    f"<html><body>{html}</body></html>\r\n------=_Part_1--\r\n")
        elif mixed and number % 6 == 2:
            path = path.with_suffix(".txt")
            body = "Summary\nDecided things.\nTranscript\n" + "".join(f"Alex: {line}\n" for line in body.splitlines())
        path.write_text(body, encoding="utf-8", newline="")
