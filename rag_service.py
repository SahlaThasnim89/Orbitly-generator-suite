"""Lightweight retrieval over uploaded business documents (lexical, BM25-style).

No embedding API is required: documents are split into overlapping chunks and
ranked against a query with BM25 term scoring. This works offline and keeps the
voice agent grounded in the business's own documents at zero extra cost.
"""

import math
import re

CHUNK_SIZE = 900
CHUNK_OVERLAP = 150
MAX_CHUNKS_PER_DOC = 200

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)

_STOPWORDS = {
    "a", "an", "the", "and", "or", "but", "is", "are", "was", "were", "be", "been",
    "am", "do", "does", "did", "to", "of", "in", "on", "at", "for", "with", "by",
    "from", "up", "about", "into", "over", "after", "this", "that", "these", "those",
    "it", "its", "as", "if", "then", "than", "so", "we", "you", "your", "our", "i",
    "my", "me", "he", "she", "they", "them", "his", "her", "their", "have", "has",
    "had", "will", "would", "can", "could", "should", "may", "might", "there", "here",
}


def tokenize(text):
    return [
        token.lower()
        for token in _TOKEN_RE.findall(text or "")
        if len(token) > 1 and token.lower() not in _STOPWORDS
    ]


def chunk_text(text, size=CHUNK_SIZE, overlap=CHUNK_OVERLAP):
    """Split text into overlapping chunks, preferring line/sentence boundaries."""
    text = (text or "").strip()
    if not text:
        return []
    chunks = []
    start = 0
    length = len(text)
    while start < length and len(chunks) < MAX_CHUNKS_PER_DOC:
        end = min(length, start + size)
        if end < length:
            window_start = start + size // 2
            cut = max(
                text.rfind("\n", window_start, end),
                text.rfind(". ", window_start, end),
            )
            if cut > start:
                end = cut + 1
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= length:
            break
        start = max(end - overlap, start + 1)
    return chunks


def rank_chunks(query, chunks, limit=4):
    """Return the top chunks for a query using BM25 scoring.

    `chunks` is a list of dicts containing at least {"content": str}; any extra
    metadata (e.g. filename) is preserved in the returned dicts.
    """
    query_tokens = tokenize(query)
    if not query_tokens or not chunks:
        return []

    docs_tokens = [tokenize(chunk.get("content", "")) for chunk in chunks]
    n_docs = len(chunks)
    avg_len = sum(len(tokens) for tokens in docs_tokens) / max(n_docs, 1) or 1.0

    doc_freq = {}
    for tokens in docs_tokens:
        for token in set(tokens):
            doc_freq[token] = doc_freq.get(token, 0) + 1

    query_terms = set(query_tokens)
    k1, b = 1.2, 0.75
    scored = []
    for chunk, tokens in zip(chunks, docs_tokens):
        if not tokens:
            continue
        term_freq = {}
        for token in tokens:
            if token in query_terms:
                term_freq[token] = term_freq.get(token, 0) + 1
        if not term_freq:
            continue
        score = 0.0
        doc_len = len(tokens)
        for term, freq in term_freq.items():
            df = doc_freq.get(term, 0)
            idf = math.log(1 + (n_docs - df + 0.5) / (df + 0.5))
            denom = freq + k1 * (1 - b + b * doc_len / avg_len)
            score += idf * (freq * (k1 + 1)) / denom
        if score > 0:
            item = dict(chunk)
            item["score"] = round(score, 3)
            scored.append(item)

    scored.sort(key=lambda item: item.get("score", 0), reverse=True)
    return scored[:limit]


def format_context(chunks, max_chars=2500):
    """Render retrieved chunks as compact context for the LLM."""
    parts = []
    used = 0
    for chunk in chunks:
        block = f"[{chunk.get('filename', 'document')}] {chunk.get('content', '').strip()}"
        if used + len(block) > max_chars:
            remaining = max_chars - used
            if remaining > 120:
                parts.append(block[:remaining])
            break
        parts.append(block)
        used += len(block)
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Semantic + hybrid retrieval (BM25 + embeddings fused with RRF)
# ---------------------------------------------------------------------------

MIN_SEMANTIC_SCORE = 0.2


def cosine_similarity(a, b):
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for x, y in zip(a, b):
        dot += x * y
        norm_a += x * x
        norm_b += y * y
    if norm_a <= 0 or norm_b <= 0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


def rank_semantic(query_vector, chunks, limit=4, min_score=MIN_SEMANTIC_SCORE):
    """Rank chunks by cosine similarity to the query embedding."""
    if not query_vector:
        return []
    scored = []
    for chunk in chunks:
        vector = chunk.get("embedding")
        if not vector:
            continue
        score = cosine_similarity(query_vector, vector)
        if score >= min_score:
            item = dict(chunk)
            item["score"] = round(score, 4)
            scored.append(item)
    scored.sort(key=lambda item: item.get("score", 0), reverse=True)
    return scored[:limit]


def _chunk_key(chunk):
    return (chunk.get("document_id"), chunk.get("chunk_index"))


def hybrid_search(query, chunks, query_embedding=None, limit=4, rrf_k=60):
    """Fuse BM25 keyword ranks with semantic ranks using Reciprocal Rank Fusion.

    Returns the top `limit` chunks with keyword_rank / semantic_rank / rrf_score.
    Falls back to keyword-only ranking when no query embedding is available.
    """
    if not chunks:
        return []
    candidate_k = max(limit * 3, 10)
    fused = {}

    keyword_ranked = rank_chunks(query, chunks, limit=candidate_k)
    for rank, item in enumerate(keyword_ranked, start=1):
        key = _chunk_key(item)
        entry = fused.setdefault(
            key, {k: v for k, v in item.items() if k != "embedding"}
        )
        entry["keyword_rank"] = rank
        entry["semantic_rank"] = None
        entry["keyword_score"] = item.get("score")
        entry["rrf_score"] = entry.get("rrf_score", 0.0) + 1.0 / (rrf_k + rank)

    if query_embedding:
        semantic_ranked = rank_semantic(query_embedding, chunks, limit=candidate_k)
        for rank, item in enumerate(semantic_ranked, start=1):
            key = _chunk_key(item)
            if key in fused:
                entry = fused[key]
            else:
                entry = {
                    k: v
                    for k, v in item.items()
                    if k not in ("embedding", "score")
                }
                entry["keyword_rank"] = None
                entry["semantic_rank"] = None
                entry["keyword_score"] = None
                entry["rrf_score"] = 0.0
                fused[key] = entry
            entry["semantic_rank"] = rank
            entry["semantic_score"] = item.get("score")
            entry["rrf_score"] += 1.0 / (rrf_k + rank)

    results = sorted(
        fused.values(), key=lambda entry: entry.get("rrf_score", 0.0), reverse=True
    )
    return results[:limit]
