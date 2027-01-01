"""Embedding providers for hybrid search (Kata bdq2).

Three kinds, chosen in the ignored ``config/embedding.local.json`` (``embedding-config-v1``):

* ``local-hash``: a deterministic hashed bag of words and character trigrams. Offline, no dependency, no model.
  It matches shared word pieces only, so it cannot bridge a paraphrase; it exists for air-gapped smoke runs and CI.
* ``command``: a local program you supply (any offline model). It reads ``{"texts": [...]}`` on standard input and
  writes ``{"vectors": [[...], ...]}`` to standard output. The toolkit adds no model or large dependency.
* ``openai-compatible``: ``POST <baseUrl>/embeddings`` on a provider listed in a Pi ``models.json`` (the USAi
  endpoint). Redirects are refused; retries and the concurrency cap follow the intake transport
  (``tools.intake.throttle.Limiter``).

``fingerprint`` pins provider kind, model id, dimension, normalization and stored dtype. A vector is only ever read
under the fingerprint it was written with.
"""
import hashlib
import json
from pathlib import Path
import random
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request

SCHEMA = "embedding-config-v1"
CONFIG = "config/embedding.local.json"
KINDS = ("local-hash", "command", "openai-compatible")
DTYPES = ("int8", "float32")
MAX_CHARS_LIMIT = 32000
MAX_BATCH = 256


class EmbeddingFailure(Exception):
    """An embedding step failed. ``code`` is short and body-free; the message never holds document text."""

    def __init__(self, code, message=None):
        self.code = code
        super().__init__(message or code)


class Config:
    """The validated embedding settings of one instance."""

    def __init__(self, value):
        self.value = value
        provider = value["provider"]
        self.kind, self.provider = provider["kind"], provider
        self.model = provider.get("model", "local-hash-v1" if self.kind == "local-hash" else None)
        self.dimension = provider["dimension"]
        self.dtype = value.get("dtype", "int8")
        self.max_chars = value.get("max_chars", 4000)
        self.batch_size = provider.get("batch_size", 32)
        self.concurrency = provider.get("concurrency", 2)
        self.min_similarity = value.get("min_similarity", 0.3)
        self.default_mode = value.get("default_mode", "lexical")
        self.scope = value.get("scope", "normal")  # "normal" or "all": which documents are embedded

    def identity(self):
        return {"kind": self.kind, "model": self.model, "dimension": self.dimension,
                "normalization": "l2", "dtype": self.dtype}

    @property
    def fingerprint(self):
        return hashlib.sha256(json.dumps(self.identity(), sort_keys=True).encode()).hexdigest()


def _strict(pairs):
    found = {}
    for key, value in pairs:
        if key in found:
            raise EmbeddingFailure("config-invalid", f"duplicate key in embedding config: {key}")
        found[key] = value
    return found


def _integer(value, name, low, high):
    if type(value) is not int or not low <= value <= high:
        raise EmbeddingFailure("config-invalid", f"embedding config {name} must be an integer {low}..{high}")
    return value


def parse(value):
    """A ``Config`` from the decoded file; any unknown key or bad value is refused."""
    allowed = {"schema", "provider", "dtype", "max_chars", "min_similarity", "default_mode", "scope"}
    if not isinstance(value, dict) or value.get("schema") != SCHEMA or set(value) - allowed:
        raise EmbeddingFailure("config-invalid", f"embedding config must be an object with schema {SCHEMA}")
    provider = value.get("provider")
    if not isinstance(provider, dict) or provider.get("kind") not in KINDS:
        raise EmbeddingFailure("config-invalid", "embedding config provider.kind must be one of " + ", ".join(KINDS))
    _integer(provider.get("dimension"), "provider.dimension", 8, 4096)
    if "batch_size" in provider:
        _integer(provider["batch_size"], "provider.batch_size", 1, MAX_BATCH)
    if "concurrency" in provider:
        _integer(provider["concurrency"], "provider.concurrency", 1, 16)
    kind = provider["kind"]
    if kind != "local-hash" and not (isinstance(provider.get("model"), str) and provider["model"]):
        raise EmbeddingFailure("config-invalid", "embedding config provider.model is required")
    if kind == "command" and not (isinstance(provider.get("argv"), list) and provider["argv"]
                                  and all(isinstance(item, str) for item in provider["argv"])):
        raise EmbeddingFailure("config-invalid", "embedding config provider.argv must be a list of strings")
    if kind == "openai-compatible" and not (isinstance(provider.get("models_config"), str)
                                            and isinstance(provider.get("provider", "usai"), str)):
        raise EmbeddingFailure("config-invalid", "embedding config provider.models_config is required")
    if value.get("dtype", "int8") not in DTYPES:
        raise EmbeddingFailure("config-invalid", "embedding config dtype must be int8 or float32")
    if "max_chars" in value:
        _integer(value["max_chars"], "max_chars", 200, MAX_CHARS_LIMIT)
    floor = value.get("min_similarity", 0.3)
    if isinstance(floor, bool) or not isinstance(floor, (int, float)) or not -1 <= floor <= 1:
        raise EmbeddingFailure("config-invalid", "embedding config min_similarity must be between -1 and 1")
    if value.get("default_mode", "lexical") not in ("lexical", "hybrid"):
        raise EmbeddingFailure("config-invalid", "embedding config default_mode must be lexical or hybrid")
    if value.get("scope", "normal") not in ("all", "normal"):
        raise EmbeddingFailure("config-invalid", "embedding config scope must be all or normal")
    return Config(value)


def load(root):
    """The instance's ``Config``, or None when it has no ``config/embedding.local.json``."""
    path = Path(root) / CONFIG
    if path.is_symlink():
        raise EmbeddingFailure("config-invalid", "embedding config must not be a symbolic link")
    if not path.is_file():
        return None
    try:
        return parse(json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_strict))
    except ValueError as error:
        raise EmbeddingFailure("config-invalid", f"embedding config is not valid JSON: {error}") from None


def normalize(vector):
    norm = sum(item * item for item in vector) ** 0.5
    return [item / norm for item in vector] if norm else [0.0] * len(vector)


_WORD = re.compile(r"[^\W_]+", re.UNICODE)


class HashProvider:
    """Hashed words and character trigrams: deterministic and offline, with no semantic generalization."""

    def __init__(self, config):
        self.dimension, self.calls = config.dimension, 0

    def embed(self, texts):
        self.calls += 1
        return [self._one(text) for text in texts]

    def _one(self, text):
        vector = [0.0] * self.dimension
        for word in _WORD.findall(text.lower()):
            pieces = [word] + [word[i:i + 3] for i in range(len(word) - 2)] if len(word) > 3 else [word]
            for piece in pieces:
                digest = hashlib.blake2b(piece.encode(), digest_size=8).digest()
                number = int.from_bytes(digest, "big")
                vector[number % self.dimension] += 1.0 if (number >> 63) == 0 else -1.0
        return vector


class CommandProvider:
    """A local program run once per batch; the operator chooses the model. Output is size-bounded."""

    MAX_OUTPUT = 64 * 1024 * 1024

    def __init__(self, config, *, run=subprocess.run, timeout=600):
        self.argv, self.dimension, self.run, self.timeout, self.calls = (
            list(config.provider["argv"]), config.dimension, run, timeout, 0)

    def embed(self, texts):
        self.calls += 1
        try:
            done = self.run(self.argv, input=json.dumps({"texts": texts}).encode(), capture_output=True,
                            timeout=self.timeout, check=False)
        except (OSError, subprocess.SubprocessError):
            raise EmbeddingFailure("command-failed", "the embedding command could not run") from None
        if done.returncode != 0 or len(done.stdout) > self.MAX_OUTPUT:
            raise EmbeddingFailure("command-failed", f"the embedding command failed (exit {done.returncode})")
        try:
            return _vectors(json.loads(done.stdout)["vectors"], len(texts), self.dimension)
        except (ValueError, KeyError, TypeError):
            raise EmbeddingFailure("invalid-response", "the embedding command returned no vectors") from None


def _vectors(value, count, dimension):
    if (not isinstance(value, list) or len(value) != count
            or any(not isinstance(row, list) or len(row) != dimension
                   or any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in row)
                   for row in value)):
        raise EmbeddingFailure("invalid-response", f"expected {count} vectors of dimension {dimension}")
    return [[float(item) for item in row] for row in value]


class OpenAICompatibleProvider:
    """``POST <baseUrl>/embeddings``; redirects refused, rate limits and server errors retried with backoff.

    ``gate`` (set by ``Limiter.gating``) runs each HTTP attempt inside the concurrency limiter, so a retry after a
    decrease waits for a free slot and no slot is held while sleeping. ``urlopen`` is injectable for tests."""

    RETRY_STATUS = frozenset({429, 500, 502, 503, 504})

    def __init__(self, config, *, urlopen=None, timeout=120, max_attempts=5, backoff_seconds=2.0,
                 max_wait_seconds=60.0, sleep=time.sleep, jitter=random.random):
        from tools.intake import model_review
        self.model_review = model_review
        provider = config.provider
        self.model, self.dimension = config.model, config.dimension
        settings = json.loads(Path(provider["models_config"]).expanduser().read_text())["providers"][
            provider.get("provider", "usai")]
        self.url = settings["baseUrl"].rstrip("/") + "/embeddings"
        self.key = settings["apiKey"]
        self.send_dimensions = bool(provider.get("send_dimensions"))
        self.opener = urllib.request.build_opener(model_review._NoRedirect)
        self.urlopen, self.timeout, self.max_attempts = urlopen, timeout, max_attempts
        self.backoff, self.max_wait, self.sleep, self.jitter = backoff_seconds, max_wait_seconds, sleep, jitter
        self.calls, self.retries, self.gate, self._lock = 0, {}, None, threading.Lock()

    def _attempt(self, texts):
        body = {"model": self.model, "input": texts}
        if self.send_dimensions:
            body["dimensions"] = self.dimension
        try:
            key = self.model_review.api_key(self.key)
        except self.model_review.TransportError as error:
            raise EmbeddingFailure(error.code, f"the embedding credential is unusable ({error.code})") from None
        request = urllib.request.Request(
            self.url, data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        try:
            with (self.urlopen or self.opener.open)(request, timeout=self.timeout) as response:
                value = json.loads(response.read())
        except urllib.error.HTTPError as error:
            after = self.model_review._retry_after(error)
            error.close()
            return None, (f"http-{error.code}", error.code in self.RETRY_STATUS, after)
        except (urllib.error.URLError, TimeoutError, OSError):
            return None, ("network", True, None)
        except ValueError:
            return None, ("invalid-response", False, None)
        return value, None

    def embed(self, texts):
        self.calls += 1
        for number in range(1, self.max_attempts + 1):
            value, failure = self.gate(lambda: self._attempt(texts)) if self.gate else self._attempt(texts)
            if failure is None:
                break
            code, retryable, after = failure
            if not retryable or number == self.max_attempts:
                raise EmbeddingFailure(code, f"the embedding request failed ({code})")
            delay = self.backoff * 2 ** (number - 1)
            delay = after if after is not None else delay / 2 + self.jitter() * delay / 2
            with self._lock:
                self.retries[code] = self.retries.get(code, 0) + 1
            self.sleep(min(delay, self.max_wait))
        try:
            rows = sorted(value["data"], key=lambda item: item["index"])
            return _vectors([row["embedding"] for row in rows], len(texts), self.dimension)
        except (KeyError, TypeError, ValueError):
            raise EmbeddingFailure("invalid-response", "the embedding reply was not usable") from None


def build(config, **options):
    """The provider ``config`` names (``options`` reach its constructor, for tests)."""
    if config.kind == "local-hash":
        return HashProvider(config)
    if config.kind == "command":
        return CommandProvider(config, **options)
    try:
        return OpenAICompatibleProvider(config, **options)
    except (OSError, KeyError, ValueError):
        raise EmbeddingFailure("config-invalid", "the models config for the embedding provider is unusable") from None


def embed_normalized(provider, texts):
    """Unit-length vectors for ``texts`` (an empty text stays the zero vector)."""
    return [normalize(vector) for vector in provider.embed(texts)]
