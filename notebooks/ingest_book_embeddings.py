"""
notebooks/ingest_book_embeddings.py

Plain-Python (psycopg2-based) embedding ingestion, mirroring
notebooks/ingest_ticker_news_embeddings.py from the Day 2 reference app.

Deliberately does NOT use Spark for this step, for the same reason
harvest_books_spark.py doesn't use spark.write.jdbc: writing vector(384)
columns to Lakebase reliably needs a real Postgres driver (psycopg2) doing
an explicit ::vector cast, which Spark's JDBC writer does not handle well
against this instance. Embedding a few hundred / low-thousand short book
descriptions is well within what a single Python process can do in a
couple of minutes — this doesn't need distributed compute.

Run this as a Databricks notebook (or `python -m notebooks.ingest_book_embeddings`
from the project root) any time after harvest_books_spark.py has populated
the `books` table.
"""

import argparse
import logging
import sys
import os

# See harvest_books_spark.py for why this needs a try/except: Databricks
# notebooks don't define __file__, plain `python` script execution does.
try:
    _this_dir = os.path.dirname(os.path.abspath(__file__))
except NameError:
    _this_dir = os.getcwd()

_repo_root = os.path.abspath(os.path.join(_this_dir, ".."))
if _repo_root not in sys.path:
    sys.path.append(_repo_root)

from psycopg2.extras import execute_values

from common.lakebase import get_connection
from common.embeddings import chunk_text, embed_texts, build_embedding_text, MODEL_NAME

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BATCH_SIZE = 32  # books embedded per batch; keeps memory bounded on
                  # Free Edition's serverless compute and gives clean
                  # progress logging for a live demo.


def fetch_unembedded_books(limit: int = 500) -> list[dict]:
    """
    Books that have zero rows in book_embeddings yet. LEFT JOIN + IS NULL
    is the standard "find the gap" pattern — cheaper than a NOT IN
    subquery at this table size and easy to read in a walkthrough.
    """
    sql = """
        SELECT b.book_id, b.title, b.description, b.first_sentence, b.subjects
        FROM books b
        LEFT JOIN book_embeddings e ON e.book_id = b.book_id
        WHERE e.id IS NULL
        LIMIT %s;
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (limit,))
            return [dict(r) for r in cur.fetchall()]


def write_embeddings(book_id: int, chunks: list[str], vectors: list[list[float]]) -> None:
    """Batch-insert one book's chunks. ON CONFLICT (book_id, chunk_index)
    makes reruns safe if a previous run partially failed."""
    if not chunks:
        return
    sql = """
        INSERT INTO book_embeddings (book_id, chunk_index, chunk_text, embedding, model_name)
        VALUES %s
        ON CONFLICT (book_id, chunk_index) DO UPDATE SET
            chunk_text = EXCLUDED.chunk_text,
            embedding = EXCLUDED.embedding,
            model_name = EXCLUDED.model_name;
    """
    # NOTE the %s::vector cast pattern: psycopg2's default adapter doesn't
    # know about pgvector's `vector` type, so we cast explicitly in SQL
    # and pass the embedding as a plain Python list — pgvector's psycopg2
    # integration (registered via `from pgvector.psycopg2 import register_vector`
    # in common/lakebase.py's connection setup, or handled by the %s::vector
    # cast below) takes it from there.
    values = [
        (book_id, i, chunk, vec, MODEL_NAME)
        for i, (chunk, vec) in enumerate(zip(chunks, vectors))
    ]
    with get_connection() as conn:
        with conn.cursor() as cur:
            execute_values(
                cur, sql, values, page_size=100,
                template="(%s, %s, %s, %s::vector, %s)",
            )


def run() -> dict:
    books = fetch_unembedded_books()
    logger.info("Found %d books without embeddings.", len(books))

    total_chunks = 0
    for i in range(0, len(books), BATCH_SIZE):
        batch = books[i : i + BATCH_SIZE]

        # Build the embedding text and chunk it per book, but flatten all
        # chunks in the batch into one call to embed_texts() — a single
        # batched model.encode() call is meaningfully faster than calling
        # the model once per chunk.
        per_book_chunks = {}
        flat_chunks = []
        flat_owner = []
        for book in batch:
            text = build_embedding_text(book)
            chunks = chunk_text(text)
            per_book_chunks[book["book_id"]] = chunks
            flat_chunks.extend(chunks)
            flat_owner.extend([book["book_id"]] * len(chunks))

        if not flat_chunks:
            continue

        vectors = embed_texts(flat_chunks)

        # Regroup vectors back by book_id and write.
        cursor = 0
        for book in batch:
            n = len(per_book_chunks[book["book_id"]])
            book_vectors = vectors[cursor : cursor + n]
            cursor += n
            write_embeddings(book["book_id"], per_book_chunks[book["book_id"]], book_vectors)
            total_chunks += n

        logger.info("Embedded batch %d-%d (%d books so far)", i, i + len(batch), i + len(batch))

    logger.info("Done. %d books processed, %d chunks embedded.", len(books), total_chunks)
    return {"books_processed": len(books), "chunks_embedded": total_chunks}


if __name__ == "__main__":
    # Same command-line-Parameters credential wiring as harvest_books_spark.py
    # — see that file's __main__ block for the full explanation.
    parser = argparse.ArgumentParser(description="Embed unembedded books into Lakebase")
    parser.add_argument("--lakebase-instance-name", default=os.environ.get("LAKEBASE_INSTANCE_NAME"))
    parser.add_argument("--pguser", default=os.environ.get("PGUSER"))
    parser.add_argument("--pgdatabase", default=os.environ.get("PGDATABASE", "databricks_postgres"))
    args, _unknown = parser.parse_known_args()

    if args.lakebase_instance_name:
        os.environ["LAKEBASE_INSTANCE_NAME"] = args.lakebase_instance_name
    if args.pguser:
        os.environ["PGUSER"] = args.pguser
    os.environ["PGDATABASE"] = args.pgdatabase

    run()
