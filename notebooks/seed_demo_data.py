"""
notebooks/seed_demo_data.py

Creates a couple of demo users and, once books/embeddings exist, some
sample list_items and ratings so the app isn't empty on first look —
useful for a screenshot-driven submission and for the agent demo
(recommend_books needs a user with at least one 'read' book to prove the
exclusion logic actually works).

Run AFTER harvest_books_spark.py and ingest_book_embeddings.py.
"""

import argparse
import logging
import random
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

from common.lakebase import get_connection

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

DEMO_USERS = [
    {"username": "alex_reads", "email": "alex@example.com"},
    {"username": "sam_bookworm", "email": "sam@example.com"},
]

SAMPLE_REVIEWS = [
    "Faster pace than I expected, couldn't put it down.",
    "Beautifully written but a slow start.",
    "Loved the characters, plot dragged a bit in the middle.",
    "Exactly the tone I was hoping for.",
]


def run():
    with get_connection() as conn:
        with conn.cursor() as cur:
            user_ids = []
            for u in DEMO_USERS:
                cur.execute(
                    """INSERT INTO users (username, email) VALUES (%s, %s)
                       ON CONFLICT (username) DO UPDATE SET email = EXCLUDED.email
                       RETURNING user_id;""",
                    (u["username"], u["email"]),
                )
                user_ids.append(cur.fetchone()["user_id"])

            cur.execute("SELECT book_id FROM books LIMIT 20;")
            book_ids = [r["book_id"] for r in cur.fetchall()]

            if not book_ids:
                logger.warning(
                    "No books found — run harvest_books_spark.py before seeding demo data."
                )
                return

            for user_id in user_ids:
                sample_books = random.sample(book_ids, k=min(4, len(book_ids)))
                # two "read" with a rating, two "to_read"
                for i, book_id in enumerate(sample_books):
                    status = "read" if i < 2 else "to_read"
                    cur.execute(
                        """INSERT INTO list_items (user_id, book_id, status)
                           VALUES (%s, %s, %s)
                           ON CONFLICT (user_id, book_id) DO NOTHING;""",
                        (user_id, book_id, status),
                    )
                    if status == "read":
                        cur.execute(
                            """INSERT INTO ratings (user_id, book_id, rating, review_text)
                               VALUES (%s, %s, %s, %s)
                               ON CONFLICT (user_id, book_id) DO NOTHING;""",
                            (user_id, book_id, random.randint(3, 5), random.choice(SAMPLE_REVIEWS)),
                        )

    logger.info("Seeded %d demo users with sample list items/ratings.", len(user_ids))


if __name__ == "__main__":
    # Same command-line-Parameters credential wiring as harvest_books_spark.py.
    parser = argparse.ArgumentParser(description="Seed demo users/list items/ratings")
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
