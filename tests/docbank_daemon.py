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


def binary():
    found = os.environ.get("DOCBANK_BIN") or shutil.which("docbank")
    return found if found and os.access(found, os.X_OK) else None


class Daemon:
    def __init__(self, *, api_only=True, home=None):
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
            config.write_text("[intake]\napi_only = true\n" if api_only else "")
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
        self.stop()
        raise RuntimeError("the scratch docbank daemon did not start")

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
