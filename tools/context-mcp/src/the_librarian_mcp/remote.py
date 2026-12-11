"""Streamable-HTTP exposure of the read-only server: authentication, probes and startup checks.

The MCP tools are unchanged; this module only decides who may reach ``/mcp`` and reports liveness
(``/healthz``) and readiness (``/readyz``). Probes carry no corpus data and need no credentials.
"""

import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import time

MIN_TOKEN_CHARS = 32
READY_CACHE_SECONDS = 2.0
PROBES = {"/healthz", "/readyz"}


def _lines(path: Path, label: str, *, private: bool) -> list[str]:
    """Non-comment lines of a file. ``private`` refuses a file other users can read; group access is
    allowed because Kubernetes (fsGroup) and ECS volumes grant the container's group."""
    try:
        info = os.stat(path)
    except OSError as error:
        raise ValueError(f"{label} file is missing or unreadable: {path}") from error
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{label} must be a regular file: {path}")
    if private and info.st_mode & 0o007:
        raise ValueError(f"{label} file must not be accessible to other users (chmod 600 or 640): {path}")
    values = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            values.append(line)
    return values


def _header_name(name: str) -> str:
    if not name or not all(c.isascii() and (c.isalnum() or c == "-") for c in name):
        raise ValueError("--proxy-auth-header must be a plain HTTP header name")
    return name.lower()


class Authenticator:
    """Bearer tokens read from private files, or a subject header set by a trusted reverse proxy."""

    def __init__(self, bearer_token_files=(), proxy_header: str | None = None, proxy_allowed_file=None,
                 bearer_token_envs=(), environ=None):
        if (bearer_token_files or bearer_token_envs) and proxy_header is not None:
            raise ValueError("Choose either bearer tokens or a proxy authentication header, not both")
        self.tokens: tuple[bytes, ...] = ()
        self.proxy_header = None if proxy_header is None else _header_name(proxy_header)
        self.allowed: frozenset[str] | None = None
        tokens = []
        for path in bearer_token_files:
            found = _lines(Path(path), "Bearer token", private=True)
            if not found:
                raise ValueError(f"Bearer token file holds no tokens: {path}")
            if any(len(token) < MIN_TOKEN_CHARS for token in found):
                raise ValueError(f"Bearer tokens must be at least {MIN_TOKEN_CHARS} characters: {path}")
            tokens.extend(token.encode("utf-8") for token in found)
        environ = os.environ if environ is None else environ
        for name in bearer_token_envs:
            # An orchestrator secret injected as an environment variable (ECS ``secrets``, a Kubernetes ``secretKeyRef``).
            found = [part for part in re.split(r"[\s,]+", environ.get(name, "")) if part]
            if not found:
                raise ValueError(f"Environment variable {name} holds no bearer tokens")
            if any(len(token) < MIN_TOKEN_CHARS for token in found):
                raise ValueError(f"Bearer tokens must be at least {MIN_TOKEN_CHARS} characters: ${name}")
            tokens.extend(token.encode("utf-8") for token in found)
        self.tokens = tuple(tokens)
        if proxy_allowed_file is not None:
            if self.proxy_header is None:
                raise ValueError("--proxy-allowed-subjects-file requires --proxy-auth-header")
            self.allowed = frozenset(_lines(Path(proxy_allowed_file), "Allowed subjects", private=False))

    @property
    def enabled(self) -> bool:
        return bool(self.tokens) or self.proxy_header is not None

    def permits(self, headers: dict[bytes, bytes]) -> bool:
        if self.proxy_header is not None:
            subject = headers.get(self.proxy_header.encode(), b"").decode("utf-8", "replace").strip()
            return bool(subject) and (self.allowed is None or subject in self.allowed)
        if not self.tokens:
            return False
        scheme, _, value = headers.get(b"authorization", b"").partition(b" ")
        if scheme.lower() != b"bearer" or not value:
            return False
        # Compare against every token so the time taken does not reveal which one matched.
        matched = False
        for token in self.tokens:
            matched |= hmac.compare_digest(token, value)
        return matched


def check_port(port: int) -> int:
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("--port must be between 0 and 65535")
    return port


def check_bind(host: str, auth: Authenticator, *, insecure_no_auth: bool = False) -> str:
    """Refuse a listener that would serve the corpus without authentication beyond this machine."""
    if not host:
        raise ValueError("--host must name an address")
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if auth.enabled:
        return host
    if not insecure_no_auth:
        raise ValueError("Remote transport requires authentication: set --bearer-token-file, --bearer-token-env or "
                         "--proxy-auth-header (or --insecure-no-auth on loopback for local tests)")
    if not loopback:
        raise ValueError("--insecure-no-auth is allowed only on a loopback --host; "
                         "non-loopback listeners require authentication")
    return host


async def _respond(send, status: int, body: bytes, headers=()):
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
        (b"cache-control", b"no-store"), *headers]})
    await send({"type": "http.response.body", "body": body})


class Gate:
    """ASGI wrapper: public probes, authenticated everything else. Lifespan passes through."""

    def __init__(self, app, auth: Authenticator, ready=None, *, open_access: bool = False):
        # ``open_access`` is only ever set after ``check_bind`` accepted ``--insecure-no-auth`` on loopback.
        self.app, self.auth, self.ready, self.open_access = app, auth, ready, open_access
        self._cached: tuple[float, bool, str | None] | None = None

    async def readiness(self) -> tuple[bool, str | None]:
        now = time.monotonic()
        if self._cached is not None and now - self._cached[0] < READY_CACHE_SECONDS:
            return self._cached[1], self._cached[2]
        ok, reason = (True, None) if self.ready is None else await self.ready()
        self._cached = (now, ok, reason)
        return ok, reason

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path, method = scope["path"], scope["method"]
        if path in PROBES and method in {"GET", "HEAD"}:
            if path == "/healthz":
                return await _respond(send, 200, b'{"status":"ok"}')
            ok, reason = await self.readiness()
            body = {"ready": True} if ok else {"ready": False, "reason": reason}
            return await _respond(send, 200 if ok else 503, json.dumps(body).encode())
        headers = {key.lower(): value for key, value in scope["headers"]}
        if not self.open_access and not self.auth.permits(headers):
            return await _respond(send, 401, b'{"error":"unauthorized"}',
                                  [(b"www-authenticate", b"Bearer")])
        return await self.app(scope, receive, send)


def add_options(parser):
    group = parser.add_argument_group("remote transport (streamable-http)")
    group.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    group.add_argument("--host", default="127.0.0.1", help="Bind address (default: loopback)")
    group.add_argument("--port", type=int, default=8080)
    group.add_argument("--bearer-token-file", type=Path, action="append", default=[],
                       help="File of accepted bearer tokens, one per line, not accessible to other users "
                            "(repeatable; list two tokens to rotate)")
    group.add_argument("--bearer-token-env", action="append", default=[], metavar="NAME",
                       help="Name of an environment variable holding accepted bearer tokens, whitespace or "
                            "comma separated (for orchestrator-injected secrets; repeatable)")
    group.add_argument("--proxy-auth-header", default=None,
                       help="Trust this header, set by a reverse proxy that does the OIDC login and is the only "
                            "route to this port, as the caller's identity")
    group.add_argument("--proxy-allowed-subjects-file", type=Path, default=None,
                       help="Accept only these header values (one per line); default: any non-empty value")
    group.add_argument("--insecure-no-auth", action="store_true",
                       help="Serve without authentication on loopback only (tests)")
    return parser


REMOTE_KEYS = ("transport", "host", "port", "bearer_token_file", "bearer_token_env", "proxy_auth_header",
               "proxy_allowed_subjects_file", "insecure_no_auth")


def split_options(values: dict) -> tuple[dict, dict]:
    """``(config options, remote options)`` from the parsed arguments."""
    remote = {key: values[key] for key in REMOTE_KEYS}
    return {key: value for key, value in values.items() if key not in REMOTE_KEYS}, remote


def authenticator(remote: dict) -> Authenticator:
    if remote["transport"] == "stdio":
        defaults = {"host": "127.0.0.1", "port": 8080, "bearer_token_file": [], "bearer_token_env": [],
                    "proxy_auth_header": None,
                    "proxy_allowed_subjects_file": None, "insecure_no_auth": False}
        if any(remote[key] != value for key, value in defaults.items()):
            raise ValueError("--host, --port and the authentication options need --transport streamable-http")
        return Authenticator()
    check_port(remote["port"])
    auth = Authenticator(remote["bearer_token_file"], remote["proxy_auth_header"],
                         remote["proxy_allowed_subjects_file"], remote["bearer_token_env"])
    check_bind(remote["host"], auth, insecure_no_auth=remote["insecure_no_auth"])
    return auth
