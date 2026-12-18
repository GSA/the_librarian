"""A small HTTP client for a docbank daemon (Kata 34vb): standard library only, body-free errors.

The daemon URL and API key are deployment data. They come from the instance's ignored
``config/docbank.local.json`` (``{"url": ..., "api_key_file": ..., "vault_root": ..., "backup_repo": ...}``; ``backup_repo`` is the daemon-host
directory of the vault's backup repository, used only by the ``docbank`` Backup backend) or from explicit
arguments, never from the repository. ``api_key_file`` is relative to the instance root or absolute and must
not be readable by group or others. A plain ``http`` URL is accepted only for a loopback host, so the key never
crosses a network in the clear.

A refusal raises ``tools.substrate.errors.DocumentStoreFailure``. Its message holds the HTTP status and the
daemon's short problem code, never the daemon's detail text (which can name paths) or any document bytes.
"""
import base64
import http.client
import ipaddress
import json
from pathlib import Path
import stat
import urllib.parse

from tools.substrate.errors import (
    BACKEND_CONFIG, BACKEND_REFUSED, BACKEND_UNAVAILABLE, DIGEST_MISMATCH, DocumentStoreFailure,
    STALE_REVISION)

CONFIG_FILE = "config/docbank.local.json"
CONFIG_FIELDS = {"url", "api_key_file", "vault_root", "backup_repo"}
DEFAULT_VAULT_ROOT = "/librarian"
MAX_CONFIG = 8192
MAX_LINE = 65536
TIMEOUT = 120
BACKUP_TIMEOUT = 3600  # a capture, verification or restore reads every byte


class _Response(http.client.HTTPResponse):
    """An ``HTTPResponse`` that keeps the HTTP trailers of a chunked body (``http.client`` discards them).

    The daemon sends ``Content-Digest`` after the bytes, so it is available only once the body was read."""
    trailers = None

    def _read_and_discard_trailer(self):
        found = {}
        while True:
            line = self.fp.readline(MAX_LINE + 1)
            if len(line) > MAX_LINE:
                raise http.client.LineTooLong("trailer line")
            if line in (b"\r\n", b"\n", b""):
                break
            name, _, value = line.decode("latin-1").partition(":")
            found[name.strip().lower()] = value.strip()
        self.trailers = found


class _Connection(http.client.HTTPConnection):
    response_class = _Response


class _TlsConnection(http.client.HTTPSConnection):
    response_class = _Response


class Response:
    def __init__(self, status, headers, body, trailers):
        self.status, self.headers, self.body, self.trailers = status, headers, body, trailers or {}

    def json(self):
        try:
            return json.loads(self.body)
        except ValueError as error:
            raise DocumentStoreFailure(BACKEND_UNAVAILABLE, "docbank answered with something that is not JSON") from error


def digest_header(value):
    """The raw SHA-256 hex digest an RFC 9530 ``Content-Digest`` value (``sha-256=:<base64>:``) carries, or None."""
    for part in (value or "").split(","):
        name, _, rest = part.strip().partition("=")
        if name.lower() == "sha-256" and rest.startswith(":") and rest.endswith(":") and len(rest) > 2:
            try:
                return base64.b64decode(rest[1:-1], validate=True).hex()
            except ValueError:
                return None
    return None


def _loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _config_failure(message):
    return DocumentStoreFailure(BACKEND_CONFIG, message)


def read_key(path):
    """The API key in ``path``: a regular file nobody but its owner can read."""
    path = Path(path)
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise _config_failure("The API key file must be a regular file readable only by its owner")
        key = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as error:
        raise _config_failure("The API key file cannot be read") from error
    if not key or any(ord(c) < 33 or ord(c) > 126 for c in key):
        raise _config_failure("The API key file does not hold one printable key")
    return key


def load_config(root):
    """The instance's docbank settings (``{}`` when the file is absent)."""
    path = Path(root) / CONFIG_FILE
    if not path.exists() and not path.is_symlink():
        return {}
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CONFIG:
            raise _config_failure(f"{CONFIG_FILE} must be a regular file of at most {MAX_CONFIG} bytes")
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise _config_failure(f"{CONFIG_FILE} cannot be read as JSON") from error
    if not isinstance(value, dict) or set(value) - CONFIG_FIELDS or not all(isinstance(v, str) for v in value.values()):
        raise _config_failure(f"{CONFIG_FILE} holds only the string fields: " + ", ".join(sorted(CONFIG_FIELDS)))
    return value


def check_vault_root(value):
    """``value`` as a docbank directory path the backend may own: absolute, normalised, no ``.``/``..``/empty
    segment and no control or backslash character; otherwise ``backend-config``."""
    if not isinstance(value, str) or not value.startswith("/") or value == "/" or len(value) > 512 \
            or value.endswith("/") or any(ord(c) < 32 or ord(c) == 127 or c == "\\" for c in value) \
            or any(part in ("", ".", "..") for part in value[1:].split("/")):
        raise _config_failure("The docbank vault root must be a normalised absolute path such as /librarian")
    return value


class Client:
    def __init__(self, url, api_key, *, timeout=TIMEOUT):
        try:
            parts = urllib.parse.urlsplit(url or "")
            host, port = parts.hostname, parts.port  # either raises ValueError for a malformed host or port
        except (ValueError, AttributeError, TypeError) as error:
            raise _config_failure("The docbank URL is malformed (host or port)") from error
        if parts.scheme not in ("http", "https") or not host or parts.username or parts.password \
                or parts.path not in ("", "/") or parts.query or parts.fragment:
            raise _config_failure("The docbank URL must be http(s)://host[:port] with no credentials or path")
        if parts.scheme == "http" and not _loopback(host):
            raise _config_failure("A docbank URL that is not on this machine must use https")
        if not isinstance(api_key, str) or not api_key or any(ord(c) < 33 or ord(c) > 126 for c in api_key):
            raise _config_failure("The docbank API key must be one printable token")
        self.scheme, self.host, self.port = parts.scheme, host, port
        self.api_key, self.timeout = api_key, timeout

    def _connect(self):
        cls = _TlsConnection if self.scheme == "https" else _Connection
        return cls(self.host, self.port, timeout=self.timeout)

    def send(self, method, path, *, query=None, headers=None, body=None):
        """One request; returns the ``Response`` whatever its status (a transport failure is raised)."""
        target = path + ("?" + urllib.parse.urlencode(query) if query else "")
        sent = {"X-Api-Key": self.api_key, "Accept": "application/json, application/x-ndjson, */*", **(headers or {})}
        connection = self._connect()
        try:
            connection.request(method, target, body=body, headers=sent)
            response = connection.getresponse()
            data = response.read()
            return Response(response.status, response.headers, data, getattr(response, "trailers", None))
        except (OSError, http.client.HTTPException) as error:
            raise DocumentStoreFailure(BACKEND_UNAVAILABLE, "docbank is not reachable: " + type(error).__name__) from error
        finally:
            connection.close()

    def call(self, method, path, *, expect=(200,), **options):
        """``send``, refusing every status outside ``expect`` with a coded failure."""
        response = self.send(method, path, **options)
        if response.status not in expect:
            raise refusal(response)
        return response


def connect(root=None, *, url=None, api_key=None, api_key_file=None, timeout=TIMEOUT):
    """A ``Client`` from explicit arguments, else the instance's ``config/docbank.local.json``. An explicit
    argument is never replaced by the file: an empty or invalid one is ``backend-config``."""
    settings = load_config(root) if root is not None else {}
    url = settings.get("url") if url is None else url
    key_file = settings.get("api_key_file") if api_key_file is None else api_key_file
    if key_file is not None and (not isinstance(key_file, str) or not key_file):
        raise _config_failure("The API key file path is empty or not a string")
    if api_key is None and key_file is not None:
        path = Path(key_file)
        api_key = read_key(path if path.is_absolute() or root is None else Path(root) / path)
    return Client(url, api_key, timeout=timeout)


def problem_code(response):
    try:
        value = json.loads(response.body)
    except ValueError:
        return None
    code = value.get("code") if isinstance(value, dict) else None
    return code if isinstance(code, str) and len(code) <= 64 and code.replace("_", "").isalnum() else None


def refusal(response):
    """The ``DocumentStoreFailure`` for an unexpected response (the HTTP status and problem code only)."""
    status, code = response.status, problem_code(response)
    message = f"docbank refused with HTTP {status}" + (f" ({code})" if code else "")
    if code == "digest_mismatch":
        return DocumentStoreFailure(DIGEST_MISMATCH, message)
    if code == "stale_revision" or status == 412:
        return DocumentStoreFailure(STALE_REVISION, message)
    if status in (401, 403):
        return DocumentStoreFailure(BACKEND_REFUSED, message)
    return DocumentStoreFailure(BACKEND_UNAVAILABLE if status >= 500 else BACKEND_REFUSED, message)
