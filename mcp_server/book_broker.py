"""
mcp_server/book_broker.py

All business logic for the book agent lives here — no raw DB calls inside
the @mcp.tool functions in book_mcp_server.py. This mirrors alpaca_broker.py
from the Day 3 reference app: the MCP tool layer stays thin (parse args,
call broker, format response), and every function here returns a plain
dict/list, never a raw psycopg2 row or an HTTP response object, so it's
trivial to unit test without spinning up MCP at all.
"""

import logging

from common.lakebase import get_connection
from common.embeddings import search_similar_books

logger = logging.getLogger(__name__)


class BookNotFoundError(Exception):
    pass


class UserNotFoundError(Exception):
    pass


def _get_user_read_book_ids(user_id: int) -> list[int]:
    """Books already marked 'read' or 'abandoned' by this user — used to
    keep recommend_books() from re-suggesting something they've already
    finished or bailed on."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT book_id FROM list_items
                   WHERE user_id = %s AND status IN ('read', 'abandoned');""",
                (user_id,),
            )
            return [r["book_id"] for r in cur.fetchall()]


def semantic_search(query: str, top_k: int = 5) -> list[dict]:
    """Thin wrapper the `search_books` MCP tool calls directly — no
    exclusion filtering, just raw semantic search."""
    return search_similar_books(query, top_k=top_k)


def recommend_books(user_id: int, mood_or_taste: str, top_k: int = 5) -> dict:
    """
    The "judgment call" tool (required by the Day 3 spec — a
    recommendation must apply reasoning, not just pass through raw API
    results). Logic:
      1. Semantic search on the taste/mood description.
      2. Exclude books the user has already read or abandoned.
      3. Log each recommendation to recommendations_log, so a repeat
         question in the same session doesn't loop the same suggestion,
         and so there's an audit trail of what the agent told the user
         and why.
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM users WHERE user_id = %s;", (user_id,))
            if not cur.fetchone():
                raise UserNotFoundError(f"No user with id {user_id}")

    exclude_ids = _get_user_read_book_ids(user_id)
    results = search_similar_books(mood_or_taste, top_k=top_k, exclude_book_ids=exclude_ids)

    if results:
        with get_connection() as conn:
            with conn.cursor() as cur:
                for r in results:
                    cur.execute(
                        """INSERT INTO recommendations_log
                               (user_id, query_text, recommended_book_id, reason)
                           VALUES (%s, %s, %s, %s);""",
                        (
                            user_id,
                            mood_or_taste,
                            r["book_id"],
                            f"Matched on: {r['chunk_text'][:200]}",
                        ),
                    )

    return {
        "query": mood_or_taste,
        "excluded_already_read": len(exclude_ids),
        "recommendations": results,
    }


def compare_books(book_id_1: int, book_id_2: int) -> dict:
    """
    Pull both books' description/subjects/first_sentence side by side so
    the agent's LLM layer can reason about the comparison in its final
    answer. This tool deliberately does NOT try to generate the
    comparison itself — that's the agent's job; the tool's job is to
    fetch clean, complete source material.
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT book_id, title, author, first_publish_year, subjects,
                          description, first_sentence
                   FROM books WHERE book_id = ANY(%s);""",
                ([book_id_1, book_id_2],),
            )
            rows = {r["book_id"]: dict(r) for r in cur.fetchall()}

    missing = [b for b in (book_id_1, book_id_2) if b not in rows]
    if missing:
        raise BookNotFoundError(f"book_id(s) not found: {missing}")

    return {"book_1": rows[book_id_1], "book_2": rows[book_id_2]}


def add_to_reading_list(user_id: int, book_id: int, status: str = "to_read") -> dict:
    """Write action: add or update a book on a user's list."""
    if status not in ("to_read", "reading", "read", "abandoned"):
        raise ValueError(f"invalid status '{status}'")

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM users WHERE user_id = %s;", (user_id,))
            if not cur.fetchone():
                raise UserNotFoundError(f"No user with id {user_id}")
            cur.execute("SELECT book_id FROM books WHERE book_id = %s;", (book_id,))
            if not cur.fetchone():
                raise BookNotFoundError(f"No book with id {book_id}")

            cur.execute(
                """INSERT INTO list_items (user_id, book_id, status)
                   VALUES (%s, %s, %s)
                   ON CONFLICT (user_id, book_id)
                   DO UPDATE SET status = EXCLUDED.status, updated_at = now()
                   RETURNING item_id, status;""",
                (user_id, book_id, status),
            )
            row = cur.fetchone()
    return dict(row)


def log_rating(user_id: int, book_id: int, rating: int, review_text: str = None) -> dict:
    """Write action: record a rating/review once a user finishes a book.
    Also flips the list_items status to 'read' — same behavior as the
    human-facing /api/ratings endpoint in app/app.py, kept consistent so
    the agent and the web UI never leave the data in different states."""
    if not (1 <= int(rating) <= 5):
        raise ValueError("rating must be between 1 and 5")

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO ratings (user_id, book_id, rating, review_text)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (user_id, book_id)
                   DO UPDATE SET rating = EXCLUDED.rating, review_text = EXCLUDED.review_text
                   RETURNING rating_id, rating;""",
                (user_id, book_id, rating, review_text),
            )
            row = cur.fetchone()
            cur.execute(
                """UPDATE list_items SET status = 'read', updated_at = now()
                   WHERE user_id = %s AND book_id = %s;""",
                (user_id, book_id),
            )
    return dict(row)
