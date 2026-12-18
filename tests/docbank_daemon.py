"""A scratch API-only-intake docbank daemon (``[intake] api_only = true``; needs a build with ``GET /api/v1/restrictions``) for tests (Kata 34vb).

``DOCBANK_BIN`` (or ``docbank`` on PATH) names the binary; without one, ``binary()`` is None and tests skip with
a clear reason. Each daemon gets its own private vault and API key in a temporary directory, listens on an
ephemeral loopback port and is stopped and removed with the case. Only synthetic bytes ever reach it."""
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import time

SKIP = "no docbank binary: set DOCBANK_BIN or put docbank on PATH"


# The built-in ``local-text`` profile needs an embedding server download, so extraction tests configure the same
# readers as a plain rendition profile. ``DESCRIPTOR`` is the identity of ``document/localtext`` without the Office
# reader (docbank prints it as ``localtext.Descriptor(localtext.Profile{})``); a build whose readers differ refuses
# to start, and ``Daemon`` says so.
DESCRIPTOR = "efc727d4c386b4b538b15de6fdf9928fc45b887ab282a16da964a65e87908f54"
RENDITION_PROFILE = "librarian-local-text"
RENDITION_CONFIG = f"""
[credential_bindings.local-text]
environment_variable = "LIBRARIAN_UNUSED_LOCAL_TEXT"

[rendition_profiles.{RENDITION_PROFILE}]
adapter_contract = "docbank-local-text-rendition/v1"
descriptor_id = "localtext.in-process-v1"
descriptor_fingerprint = "{DESCRIPTOR}"
credential_binding = "credential:local-text"
authorization_fingerprint = "{"1" * 64}"
deployment_fingerprint = "{"2" * 64}"
disclosure_fingerprint = "{"3" * 64}"
upload_options_fingerprint = "{"4" * 64}"
trust_boundary = "local_process"
requested_artifacts = ["structured_evidence"]
max_document_bytes = 67108864
max_response_bytes = 67108864
max_units = 1000

[retrieval_profiles.{RENDITION_PROFILE}]
lexical_limit = 20
vector_limit = 20

[processing_profiles.{RENDITION_PROFILE}]
rendition = "{RENDITION_PROFILE}"
retrieval = "{RENDITION_PROFILE}"
attachment_policy_fingerprint = "{"5" * 64}"
completeness_fingerprint = "{"6" * 64}"
consent_fingerprint = "{"7" * 64}"
lexical_segmenter_fingerprint = "{"8" * 64}"
normalizer_fingerprint = "{"9" * 64}"
sanitizer_fingerprint = "{"a" * 64}"
max_document_chars = 1000000
max_segment_runes = 4096
max_unit_runes = 1000000
retain_sanitized_markdown = true
trust_boundary = "vault"
"""


def binary():
    found = os.environ.get("DOCBANK_BIN") or shutil.which("docbank")
    return found if found and os.access(found, os.X_OK) else None


class Daemon:
    def __init__(self, *, api_only=True, extra_config="", home=None):
        """``home``: an existing vault (a restored one) to serve instead of a fresh private vault; it is left in place
        when the daemon stops, and gets the API-only configuration a restore does not carry."""
        self.directory = Path(tempfile.mkdtemp(prefix="librarian-docbank-"))
        self.home = Path(home) if home is not None else self.directory / "vault"
        self.kept = home is not None
        if not self.kept:
            self.home.mkdir(mode=0o700)
        self.key = secrets.token_hex(16)
        config = self.home / "config.toml"
        if not self.kept or not config.exists():
            config.write_text(("[intake]\napi_only = true\n" if api_only else "") + extra_config)
        env = {**os.environ, "DOCBANK_HOME": str(self.home), "DOCBANK_API_PORT": "0", "DOCBANK_API_KEY": self.key,
               "DOCBANK_TELEMETRY_ENABLED": "0", "TELEMETRY_ENABLED": "0", "TMPDIR": str(self.directory)}
        self.log = (self.directory / "log").open("wb")
        self.process = subprocess.Popen([binary(), "daemon", "run"], env=env, stdout=self.log, stderr=subprocess.STDOUT)
        self.url = self._wait()

    def _wait(self):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                break
            for record in self.home.glob("daemon.*.json"):
                try:
                    address = json.loads(record.read_text())["address"]
                except (ValueError, KeyError, OSError):
                    continue
                if (self.directory / "log").read_text().count("daemon listening"):
                    return "http://" + address
            time.sleep(0.1)
        failure = (self.directory / "log").read_text(errors="replace").strip().splitlines()[-1:]
        self.stop()
        raise RuntimeError("the scratch docbank daemon did not start: " + (failure[0][:300] if failure else "no output"))

    def key_file(self):
        path = self.directory / "api.key"
        path.write_text(self.key)
        path.chmod(0o600)
        return path

    def blob(self, sha256):
        """The retained file of a blob (loose layout), for tests that damage or remove it."""
        return self.home / "blobs" / sha256[:2] / sha256

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(20)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self.log.close()
        shutil.rmtree(self.directory, ignore_errors=True)
