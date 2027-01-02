"""Dry run: what embedding a scope would cost, without embedding anything (Kata bdq2).

Reads the published index only and reports counts and bytes: documents, sections by kind, passages, distinct
texts (the vectors actually needed), the vector store's size at each dtype and the embedding calls a full sync
would make for the configured batch size. Reuse is counted against the store when it exists.
"""
import math

from tools.hybrid import passages as unit, store as vectors

DTYPE_BYTES = {"int8": 1, "float32": 4}


def estimate(connection, config, *, store=None, scope=None, max_chars=None, dimension=None):
    """A body-free report for ``scope`` (default the config's), optionally under another ``max_chars`` or
    ``dimension`` so alternatives can be compared before anything is embedded."""
    scope = scope or config.scope
    max_chars = max_chars or config.max_chars
    dimension = dimension or config.dimension
    documents = unit.documents(connection, scope)
    kinds = {}
    for kind, count in connection.execute("SELECT kind,count(*) FROM sections GROUP BY kind"):
        kinds[kind] = count
    in_scope = {path for path, _, _ in documents}
    sections = sum(count for path, count in connection.execute("SELECT path,count(*) FROM sections GROUP BY path")
                   if path in in_scope)
    passage_count, distinct = 0, {}
    for path in sorted(in_scope):
        for item in unit.document_passages(connection, path, max_chars):
            passage_count += 1
            distinct.setdefault(item["content_sha256"], len(item["text"]))
    reusable = 0
    if store is not None and dimension == config.dimension:  # another dimension is another fingerprint: no reuse
        fingerprint = bytes.fromhex(config.fingerprint)
        held = {bytes(row[0]) for row in store.execute("SELECT content_sha256 FROM vectors WHERE fingerprint=?",
                                                       (fingerprint,))}
        reusable = sum(1 for sha in distinct if bytes.fromhex(sha) in held)
    needed = len(distinct) - reusable
    return {
        "scope": scope, "max_chars": max_chars, "dimension": dimension,
        "documents_in_scope": len(documents), "sections_in_scope": sections,
        "sections_by_kind_all_documents": kinds, "passages": passage_count,
        "vectors_needed": len(distinct), "vectors_reusable": reusable, "vectors_to_embed": needed,
        "embedding_calls": math.ceil(needed / config.batch_size) if needed else 0,
        "batch_size": config.batch_size, "embedded_characters": sum(distinct.values()),
        "store_bytes": {name: len(distinct) * (dimension * width + vectors.OVERHEAD["vector_row"])
                        + passage_count * vectors.OVERHEAD["passage_row"]
                        for name, width in DTYPE_BYTES.items()},
        "vector_per_section_bytes": {name: sections * dimension * width for name, width in DTYPE_BYTES.items()},
    }
