"""How the ``search`` and ``status`` commands reach hybrid search (Kata bdq2). Kept out of ``cli.py`` to keep that
adapter's edits small; importing this module imports nothing heavy."""
from tools.hybrid import providers, store as vectors

MODES = ("lexical", "hybrid")


def requested(args_mode, config):
    """The mode a search asks for: the argument, else the instance's ``default_mode``, else ``lexical``."""
    return args_mode or (config.default_mode if config is not None else "lexical")


def wrap(retriever, root, db, mode, as_of=None):
    """``retriever`` (the local backend) as a ``HybridRetriever``, or unchanged when no embedding config exists and
    the request is lexical. A hybrid request without configuration is refused, never served lexically."""
    from tools.substrate.errors import REFUSED, RetrieverFailure
    try:
        config = providers.load(root)
    except providers.EmbeddingFailure as failure:
        raise RetrieverFailure(REFUSED, str(failure)) from failure
    mode = requested(mode, config)
    if config is None:
        if mode == "hybrid":
            raise RetrieverFailure("hybrid-unavailable", f"hybrid search needs {providers.CONFIG}; "
                                                         "none is configured (search with mode lexical)")
        return retriever
    from tools.hybrid.retriever import HybridRetriever
    if mode == "lexical":
        return HybridRetriever(retriever, config=config, provider=None, db=db, root=root, as_of=as_of, mode=mode)
    try:
        provider = providers.build(config)
    except providers.EmbeddingFailure as failure:
        raise RetrieverFailure("hybrid-unavailable", f"hybrid search was requested but the embedding provider "
                                                     f"is unavailable ({failure.code})") from failure
    return HybridRetriever(retriever, config=config, provider=provider, db=db, root=root, as_of=as_of, mode=mode)


def stamp(result, retriever):
    """Add ``requested_mode`` and ``actual_mode`` to a search result when hybrid search is configured."""
    details = getattr(retriever, "details", None)
    if isinstance(details, dict) and "requested_mode" in details:
        result["requested_mode"], result["actual_mode"] = details["requested_mode"], details["actual_mode"]
        for key in ("similarity_floor", "fusion", "fingerprint", "lexical_candidates", "semantic_candidates"):
            if key in details:
                result.setdefault("hybrid", {})[key] = details[key]
    return result


def status(connection, root, db):
    """The ``hybrid`` block of ``status``: vector readiness and the fingerprint, or None without configuration."""
    try:
        config = providers.load(root)
    except providers.EmbeddingFailure as failure:
        return {"configured": False, "error": failure.code}
    if config is None:
        return None
    with vectors.readable(db) as store:
        return {"configured": True, "default_mode": config.default_mode,
                **vectors.readiness(connection, store, config)}
