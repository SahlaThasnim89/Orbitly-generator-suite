"""Semantic embedding service for hybrid document retrieval.

Uses local fastembed ONNX models (no external embedding API). Embeddings are
computed at document upload and for each query; if the model cannot be loaded
(e.g. offline), calls gracefully fall back to keyword-only search.
"""

import os
import threading

DEFAULT_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"

_model = None
_model_error = None
_lock = threading.Lock()
_query_cache = {}


def hybrid_enabled():
    return os.environ.get("HYBRID_SEARCH", "1").strip().lower() not in (
        "0",
        "false",
        "off",
        "no",
    )


def model_name():
    return (os.environ.get("EMBEDDING_MODEL") or DEFAULT_MODEL).strip()


def _cache_dir():
    base = os.environ.get("DATA_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "data"
    )
    path = os.environ.get("EMBEDDING_CACHE_DIR") or os.path.join(base, "models")
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        pass
    return path


def _get_model():
    global _model, _model_error
    if _model is not None:
        return _model
    if _model_error:
        return None
    with _lock:
        if _model is not None:
            return _model
        if _model_error:
            return None
        try:
            from fastembed import TextEmbedding

            _model = TextEmbedding(model_name=model_name(), cache_dir=_cache_dir())
        except Exception as exc:
            _model_error = str(exc)
            _model = None
    return _model


def status():
    return {"hybrid": hybrid_enabled(), "model": model_name()}


def embed_texts(texts):
    """Return one embedding vector per text, or None entries when unavailable."""
    texts = list(texts or [])
    if not texts or not hybrid_enabled():
        return [None] * len(texts)
    model = _get_model()
    if model is None:
        return [None] * len(texts)
    try:
        vectors = [[float(value) for value in vector] for vector in model.embed(texts)]
    except Exception:
        return [None] * len(texts)
    if len(vectors) != len(texts):
        return [None] * len(texts)
    return vectors


def embed_query(text):
    """Embed a search query (with a small cache); returns None if unavailable."""
    text = (text or "").strip()
    if not text or not hybrid_enabled():
        return None
    key = (model_name(), text.lower())
    cached = _query_cache.get(key)
    if cached is not None:
        return cached
    model = _get_model()
    if model is None:
        return None
    try:
        vector = None
        for item in model.embed([text]):
            vector = [float(value) for value in item]
            break
    except Exception:
        return None
    if vector is not None:
        if len(_query_cache) >= 256:
            _query_cache.clear()
        _query_cache[key] = vector
    return vector


def reset():
    """Clear cached model/error state (useful for tests)."""
    global _model, _model_error
    with _lock:
        _model = None
        _model_error = None
    _query_cache.clear()
