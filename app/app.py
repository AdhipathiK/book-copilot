"""
app/app.py

The main Databricks App: a Flask application that is BOTH a REST API and
a server-rendered HTML frontend, deployed as its own Databricks App with
a Lakebase database resource attached (Day 1 pattern — ticket app becomes
reading-list app here).

Routes are grouped into three families:
  1. HTML pages          — GET /, GET /books, GET /users/<id>/list
  2. Reading-list CRUD    — Day 1 pattern: create/read/update rows in Lakebase
  3. Sync + semantic search — Day 2 pattern: harvest + pgvector retrieval

The AI agent (mcp_server/) talks to Lakebase through its OWN broker module,
not through this Flask app's HTTP routes — that keeps the agent's write
path independent of whether the human-facing web app happens to be up.
Both share the same database and the same common/ modules, so there is
no logic duplicated, just two different front doors to the same data.
"""

import logging
import os

from flask import Flask, request, jsonify, render_template, abort

from common.lakebase import get_connection, init_schema
from common.openlibrary_client import search_books, normalize_search_doc
from common.embeddings import search_similar_books

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# Apply schema on cold start. Idempotent (IF NOT EXISTS everywhere), so
# this is safe every time the app spins up on Free Edition's
# scale-to-zero serverless compute.
with app.app_context():
    try:
        init_schema()
    except Exception:
        logger.exception("Schema init failed on startup — check Lakebase resource is attached")


# ============================================================================
# HTML pages
# ============================================================================

@app.route("/")
def index():
    """Landing page: pick or create a user, see their reading list at a glance."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id, username FROM users ORDER BY username;")
            users = cur.fetchall()
    return render_template("index.html", users=users)


@app.route("/users/<int:user_id>/list")
def reading_list_page(user_id: int):
    """A single user's reading list, grouped by status, plus a search box
    that hits /books/search under the hood (see static/app.js if you add
    client-side interactivity — kept server-rendered here for simplicity)."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id, username FROM users WHERE user_id = %s;", (user_id,))
            user = cur.fetchone()
            if not user:
                abort(404, description="User not found")

            cur.execute(
                """
                SELECT li.item_id, li.status, li.added_at, b.book_id, b.title,
                       b.author, b.cover_url
                FROM list_items li
                JOIN books b ON b.book_id = li.book_id
                WHERE li.user_id = %s
                ORDER BY li.added_at DESC;
                """,
                (user_id,),
            )
            items = cur.fetchall()
    return render_template("list.html", user=user, items=items)


# ============================================================================
# Reading-list CRUD (Day 1 pattern)
# ============================================================================

@app.route("/api/users", methods=["POST"])
def create_user():
    body = request.get_json(force=True, silent=True) or {}
    username = (body.get("username") or "").strip()
    email = body.get("email")
    if not username:
        return jsonify({"error": "username is required"}), 400

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO users (username, email) VALUES (%s, %s)
                   ON CONFLICT (username) DO UPDATE SET email = EXCLUDED.email
                   RETURNING user_id, username, email, created_at;""",
                (username, email),
            )
            user = cur.fetchone()
    return jsonify(dict(user)), 201


@app.route("/api/list_items", methods=["POST"])
def add_list_item():
    """Add a book to a user's reading list. Idempotent on (user_id, book_id)."""
    body = request.get_json(force=True, silent=True) or {}
    user_id = body.get("user_id")
    book_id = body.get("book_id")
    status = body.get("status", "to_read")

    if not user_id or not book_id:
        return jsonify({"error": "user_id and book_id are required"}), 400
    if status not in ("to_read", "reading", "read", "abandoned"):
        return jsonify({"error": "invalid status"}), 400

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO list_items (user_id, book_id, status)
                   VALUES (%s, %s, %s)
                   ON CONFLICT (user_id, book_id)
                   DO UPDATE SET status = EXCLUDED.status, updated_at = now()
                   RETURNING item_id, user_id, book_id, status, added_at, updated_at;""",
                (user_id, book_id, status),
            )
            item = cur.fetchone()
    return jsonify(dict(item)), 201


@app.route("/api/list_items/<int:item_id>", methods=["PATCH"])
def update_list_item(item_id: int):
    """Update a list item's status (e.g. to_read -> reading -> read)."""
    body = request.get_json(force=True, silent=True) or {}
    status = body.get("status")
    if status not in ("to_read", "reading", "read", "abandoned"):
        return jsonify({"error": "invalid status"}), 400

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE list_items SET status = %s, updated_at = now()
                   WHERE item_id = %s
                   RETURNING item_id, user_id, book_id, status, updated_at;""",
                (status, item_id),
            )
            item = cur.fetchone()
            if not item:
                return jsonify({"error": "item not found"}), 404
    return jsonify(dict(item))


@app.route("/api/list_items/<int:item_id>", methods=["DELETE"])
def delete_list_item(item_id: int):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM list_items WHERE item_id = %s RETURNING item_id;", (item_id,))
            deleted = cur.fetchone()
            if not deleted:
                return jsonify({"error": "item not found"}), 404
    return jsonify({"deleted": item_id})


@app.route("/api/ratings", methods=["POST"])
def add_rating():
    body = request.get_json(force=True, silent=True) or {}
    user_id = body.get("user_id")
    book_id = body.get("book_id")
    rating = body.get("rating")
    review_text = body.get("review_text")

    if not user_id or not book_id:
        return jsonify({"error": "user_id and book_id are required"}), 400
    try:
        rating = int(rating)
        assert 1 <= rating <= 5
    except (TypeError, ValueError, AssertionError):
        return jsonify({"error": "rating must be an integer between 1 and 5"}), 400

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO ratings (user_id, book_id, rating, review_text)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (user_id, book_id)
                   DO UPDATE SET rating = EXCLUDED.rating, review_text = EXCLUDED.review_text
                   RETURNING rating_id, user_id, book_id, rating, review_text, created_at;""",
                (user_id, book_id, rating, review_text),
            )
            row = cur.fetchone()
            # A finished book should move to "read" automatically.
            cur.execute(
                """UPDATE list_items SET status = 'read', updated_at = now()
                   WHERE user_id = %s AND book_id = %s;""",
                (user_id, book_id),
            )
    return jsonify(dict(row)), 201


# ============================================================================
# Harvest + semantic search (Day 2 pattern)
# ============================================================================

@app.route("/books/sync", methods=["POST"])
def books_sync():
    """
    Ad-hoc/manual harvest trigger, mirroring POST /news/sync and
    POST /weather/sync from the Day 2 spec. In production this work
    normally runs as the scheduled Spark job (notebooks/harvest_books_spark.py);
    this endpoint exists for on-demand harvesting of a specific query from
    the UI (e.g. a user searches for an author who isn't in the corpus yet).

    Body: {"query": "tolkien", "limit": 20}
    """
    body = request.get_json(force=True, silent=True) or {}
    query = (body.get("query") or "").strip()
    limit = min(int(body.get("limit", 20)), 50)
    if not query:
        return jsonify({"error": "query is required"}), 400

    try:
        raw_docs = search_books(query, limit=limit)
    except RuntimeError as exc:
        return jsonify({"error": f"Open Library request failed: {exc}"}), 502

    synced = 0
    with get_connection() as conn:
        with conn.cursor() as cur:
            for doc in raw_docs:
                normalized = normalize_search_doc(doc, fetch_details=True)
                if not normalized.get("olid"):
                    continue
                cur.execute(
                    """INSERT INTO books
                           (olid, title, author, first_publish_year, subjects,
                            description, first_sentence, cover_url)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (olid) DO UPDATE SET
                           title = EXCLUDED.title, author = EXCLUDED.author,
                           synced_at = now()
                       RETURNING book_id;""",
                    (
                        normalized["olid"], normalized["title"], normalized["author"],
                        normalized["first_publish_year"], normalized["subjects"],
                        normalized["description"], normalized["first_sentence"],
                        normalized["cover_url"],
                    ),
                )
                synced += 1
    return jsonify({"synced": synced, "query": query})


@app.route("/books/search", methods=["POST"])
def books_search():
    """
    Semantic search over book_embeddings via pgvector cosine similarity.
    Body: {"query": "something like Dune but shorter and less military", "top_k": 5}

    Edge cases handled: empty index, missing/empty query, top_k bounds.
    """
    body = request.get_json(force=True, silent=True) or {}
    query = (body.get("query") or "").strip()
    top_k = body.get("top_k", 5)

    if not query:
        return jsonify({"error": "query is required"}), 400
    try:
        top_k = int(top_k)
    except (TypeError, ValueError):
        return jsonify({"error": "top_k must be an integer"}), 400

    try:
        results = search_similar_books(query, top_k=top_k)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if not results:
        # Distinguish "no embeddings exist yet" from "no good matches" —
        # this saves a confusing debugging session for whoever runs the
        # app before running the ingestion notebook.
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) AS n FROM book_embeddings;")
                n = cur.fetchone()["n"]
        if n == 0:
            return jsonify({
                "results": [],
                "warning": "book_embeddings is empty — run notebooks/ingest_book_embeddings.py first.",
            })
    return jsonify({"results": results})


@app.route("/health")
def health():
    """Simple liveness check for Databricks Apps' health monitoring."""
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    # Databricks Apps sets PORT; default to 8000 for local testing.
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port)
