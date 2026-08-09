"""
common/embeddings.py

Shared embedding utilities: model loading, text chunking, and the
pgvector cosine-similarity query. Both app/app.py (REST search endpoint)
and mcp_server/book_broker.py (agent tool) call search_similar_books()
from here, so the retrieval logic exists in exactly one place.

Model: sentence-transformers/all-MiniLM-L6-v2 (384 dimensions). Same
model as the Day 2 news-embeddings pipeline, chosen for two reasons:
  1. It's small enough to load on Free Edition serverless compute without
     needing a GPU.
  2. Keeping the model consistent across ingestion and query time is
     mandatory — you cannot cosine-compare vectors from two different
     embedding models.
"""

import logging
from functools import lru_cache

from sentence_transformers import SentenceTransformer

from common.lakebase import get_connection

logger = logging.getLogger(__name__)

MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
EMBEDDING_DIM = 384

CHUNK_SIZE = 800
CHUNK_OVERLAP = 100


@lru_cache(maxsize=1)
def get_model() -> SentenceTransformer:
    """
    Load the sentence-transformers model exactly once per process and
    cache it. Loading a transformer model is expensive (disk read +
    weight init) — doing it per-request would make every API call slow
    and would eventually exhaust memory on repeated cold loads.
    lru_cache(maxsize=1) gives us a process-wide singleton for free.
    """
    logger.info("Loading embedding model %s (first call only)...", MODEL_NAME)
    return SentenceTransformer(MODEL_NAME)


def chunk_text(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """
    Sliding-window chunker. Most Open Library descriptions are well under
    CHUNK_SIZE characters, so most books produce exactly one chunk — but
    some editorial descriptions (esp. for classics) run long, and chunking
    keeps embeddings focused rather than diluting a 3000-character
    description into one averaged vector.
    """
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= chunk_size:
        return [text]

    chunks = []
    start = 0
    while start < len(text):
        end = start + chunk_size
        chunks.append(text[start:end])
        if end >= len(text):
            break
        start = end - overlap
    return chunks


def build_embedding_text(book_row: dict) -> str:
    """
    Decide what text actually gets embedded for a book. This is a design
    choice worth defending in an interview: we concatenate description +
    first_sentence + subjects rather than embedding description alone,
    because first_sentence carries a lot of the TONE/PACING signal
    (short punchy sentence vs. long literary sentence) that a genre tag
    never captures — and tone/pacing is exactly what differentiates this
    project from a plain genre-matching recommender.
    """
    parts = []
    if book_row.get("description"):
        parts.append(book_row["description"])
    if book_row.get("first_sentence"):
        parts.append(f"Opening line: {book_row['first_sentence']}")
    if book_row.get("subjects"):
        parts.append("Subjects: " + ", ".join(book_row["subjects"][:10]))
    return "\n".join(parts).strip()


def embed_texts(texts: list[str]) -> list[list[float]]:
    """Embed a batch of strings, return plain Python lists (not numpy
    arrays) so they serialize cleanly into psycopg2's %s::vector cast."""
    if not texts:
        return []
    model = get_model()
    vectors = model.encode(texts, normalize_embeddings=True)
    return [v.tolist() for v in vectors]


def search_similar_books(query: str, top_k: int = 5, exclude_book_ids: list[int] = None) -> list[dict]:
    """
    Embed `query` and run a cosine-similarity search against
    book_embeddings, joined back to books for display fields.

    Used by:
      - POST /books/search in app/app.py
      - the `search_books` and `recommend_books` MCP tools

    exclude_book_ids lets callers filter out books already on a user's
    "read" list (see recommend_books in the MCP broker) without a second
    round trip.
    """
    top_k = max(1, min(top_k, 20))  # clamp per the Day 2 spec's edge-case guidance
    if not query or not query.strip():
        raise ValueError("query must be a non-empty string")

    query_vector = embed_texts([query])[0]
    exclude_book_ids = exclude_book_ids or []

    sql = """
        SELECT
            b.book_id,
            b.title,
            b.author,
            b.subjects,
            b.cover_url,
            e.chunk_text,
            1 - (e.embedding <=> %s::vector) AS similarity
        FROM book_embeddings e
        JOIN books b ON b.book_id = e.book_id
        WHERE b.book_id != ALL(%s)
        ORDER BY e.embedding <=> %s::vector
        LIMIT %s;
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (query_vector, exclude_book_ids, query_vector, top_k))
            rows = cur.fetchall()
    return [dict(r) for r in rows]
