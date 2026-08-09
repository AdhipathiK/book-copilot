"""
notebooks/harvest_books_spark.py

Spark data pipeline: harvest book records from Open Library, land them as
a Spark DataFrame, clean/deduplicate with Spark DataFrame transformations,
then write the result to Lakebase.

=== IMPORTANT: this file was rewritten after hitting real serverless
    compute restrictions. Read this before touching the harvest logic. ===

Free Edition (and any serverless compute) enforces, among other things:
  - Spark RDD APIs are not supported (no sparkContext.parallelize,
    no .mapPartitions on an RDD, no SparkContext access at all —
    JVM_ATTRIBUTE_NOT_SUPPORTED if you try).
  - User-defined functions (UDFs) cannot access the internet.
These two restrictions together rule out the "obvious" distributed
design (parallelize queries across an RDD or a UDF, hit the API from
each partition/executor). Neither RDDs nor UDFs are allowed to make
outbound HTTP calls on serverless compute — full stop.

So the actual, correct architecture on serverless compute is:
  1. HARVEST happens as plain Python on the driver — not inside Spark at
     all. We use a ThreadPoolExecutor for concurrency (this is ordinary
     Python threading, not a Spark API, so it's unaffected by any of the
     above restrictions).
  2. The harvested rows are handed to Spark via spark.createDataFrame()
     (explicitly supported on serverless, capped at 128MB per row —
     irrelevant at our scale).
  3. Spark's DataFrame API does the actual "pipeline" work: filtering,
     deduplication, and column cleanup. THIS is where Spark earns its
     keep in this project — not the network harvesting.
  4. The cleaned DataFrame is collected back to the driver and written to
     Lakebase via psycopg2 (not spark.write.jdbc — see the write section
     below for why).

Be ready to explain this in an interview: "why isn't this distributed
harvesting?" has a real, defensible answer — serverless compute
deliberately sandboxes UDFs and RDDs from doing exactly this, and that's
a genuine platform constraint, not a shortcut.
"""

import argparse
import logging
import sys
import os
from concurrent.futures import ThreadPoolExecutor, as_completed

# See DEPLOYMENT.md / README.md — this try/except handles the fact that
# Databricks notebooks don't define __file__ (they execute the notebook's
# own content directly), while plain `python notebooks/harvest_books_spark.py`
# does define it.
try:
    _this_dir = os.path.dirname(os.path.abspath(__file__))
except NameError:
    _this_dir = os.getcwd()

_repo_root = os.path.abspath(os.path.join(_this_dir, ".."))
if _repo_root not in sys.path:
    sys.path.append(_repo_root)

from pyspark.sql import SparkSession
from pyspark.sql import functions as F
from pyspark.sql.types import (
    StructType, StructField, StringType, IntegerType, ArrayType,
)
from psycopg2.extras import execute_values

from common.openlibrary_client import search_books, normalize_search_doc
from common.lakebase import get_connection

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

SEED_QUERIES = [
    "subject:science_fiction",
    "subject:fantasy",
    "subject:mystery",
    "subject:romance",
    "subject:historical_fiction",
    "subject:thriller",
    "subject:literary_fiction",
    "subject:young_adult",
]
BOOKS_PER_QUERY = 25
HARVEST_MAX_WORKERS = 4  # plain Python threads, driver-side — not a Spark setting

BOOK_SCHEMA = StructType([
    StructField("olid", StringType(), nullable=False),
    StructField("title", StringType(), nullable=False),
    StructField("author", StringType(), nullable=True),
    StructField("first_publish_year", IntegerType(), nullable=True),
    StructField("subjects", ArrayType(StringType()), nullable=True),
    StructField("description", StringType(), nullable=True),
    StructField("first_sentence", StringType(), nullable=True),
    StructField("cover_url", StringType(), nullable=True),
])


def _harvest_one_query(query: str) -> list[dict]:
    """
    Plain Python, runs on the driver (or in a driver-side thread pool).
    NOT a Spark UDF, NOT run on an executor — this is deliberate, see the
    module docstring.
    """
    rows = []
    try:
        raw_docs = search_books(query, limit=BOOKS_PER_QUERY)
    except RuntimeError as exc:
        logger.warning("Harvest failed for query '%s': %s", query, exc)
        return rows

    for doc in raw_docs:
        normalized = normalize_search_doc(doc, fetch_details=True)
        if not normalized.get("olid"):
            continue
        rows.append({
            "olid": normalized["olid"],
            "title": normalized["title"],
            "author": normalized["author"],
            "first_publish_year": normalized["first_publish_year"],
            "subjects": normalized["subjects"],
            "description": normalized["description"],
            "first_sentence": normalized["first_sentence"],
            "cover_url": normalized["cover_url"],
        })
    return rows


def harvest_all(queries: list[str]) -> list[dict]:
    """
    Driver-side concurrent harvest across all seed queries. Uses
    ThreadPoolExecutor (ordinary Python concurrency — I/O-bound HTTP
    calls are exactly what threads are good for) rather than any Spark
    parallelism primitive, because Spark parallelism primitives are what
    serverless compute disallows for this kind of work.
    """
    all_rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=HARVEST_MAX_WORKERS) as executor:
        futures = {executor.submit(_harvest_one_query, q): q for q in queries}
        for future in as_completed(futures):
            q = futures[future]
            try:
                rows = future.result()
                logger.info("Harvested %d rows for query '%s'", len(rows), q)
                all_rows.extend(rows)
            except Exception:
                logger.exception("Unexpected failure harvesting query '%s'", q)
    return all_rows


def run(spark: SparkSession) -> int:
    # --- Step 1: harvest (plain Python, driver-side) ---
    raw_rows = harvest_all(SEED_QUERIES)
    logger.info("Harvested %d raw rows total before cleaning", len(raw_rows))

    if not raw_rows:
        logger.warning("Nothing harvested — check network access / Open Library status.")
        return 0

    # --- Step 2: land as a Spark DataFrame ---
    # spark.createDataFrame from local Python data IS supported on
    # serverless compute (subject to the 128MB per-row cap, which is a
    # non-issue at this row size).
    df = spark.createDataFrame(raw_rows, schema=BOOK_SCHEMA)

    # --- Step 3: this is the actual Spark "pipeline" — DataFrame-only
    # transformations, no RDD/UDF/sparkContext usage anywhere below. ---
    cleaned_df = (
        df
        .filter(F.col("olid").isNotNull())
        .filter(F.col("title").isNotNull() & (F.length("title") > 0))
        .dropDuplicates(["olid"])
        .withColumn("subjects", F.slice(F.col("subjects"), 1, 20))
        .withColumn("description", F.coalesce(F.col("description"), F.lit("")))
        .withColumn("first_sentence", F.coalesce(F.col("first_sentence"), F.lit("")))
    )

    clean_count = cleaned_df.count()
    logger.info("Clean, deduplicated rows ready to load: %d", clean_count)

    # --- Step 4: write path — collect + psycopg2, NOT spark.write.jdbc ---
    # spark.write.jdbc is unreliable against this Lakebase instance
    # (separately from the serverless restrictions above — this is a
    # Lakebase/Postgres driver compatibility issue, not a serverless
    # restriction). Fine at this data volume; would need a different
    # write strategy at true big-data scale — a documented, known
    # limitation, not an oversight.
    rows = [r.asDict() for r in cleaned_df.collect()]
    upsert_books(rows)
    return len(rows)


def upsert_books(rows: list[dict]) -> None:
    """Batch upsert into Lakebase via psycopg2.execute_values, keyed on
    the unique `olid` constraint. ON CONFLICT makes re-runs idempotent."""
    if not rows:
        logger.info("No rows to upsert.")
        return

    sql = """
        INSERT INTO books
            (olid, title, author, first_publish_year, subjects,
             description, first_sentence, cover_url, raw_payload)
        VALUES %s
        ON CONFLICT (olid) DO UPDATE SET
            title = EXCLUDED.title,
            author = EXCLUDED.author,
            first_publish_year = EXCLUDED.first_publish_year,
            subjects = EXCLUDED.subjects,
            description = EXCLUDED.description,
            first_sentence = EXCLUDED.first_sentence,
            cover_url = EXCLUDED.cover_url,
            synced_at = now();
    """
    values = [
        (
            r["olid"], r["title"], r["author"], r["first_publish_year"],
            r["subjects"], r["description"], r["first_sentence"], r["cover_url"],
            None,  # raw_payload omitted here to keep the write light;
                   # set to json.dumps(doc) if you want full provenance.
        )
        for r in rows
    ]
    with get_connection() as conn:
        with conn.cursor() as cur:
            execute_values(cur, sql, values, page_size=100)
    logger.info("Upserted %d books into Lakebase.", len(values))


if __name__ == "__main__":
    # --- Credential wiring via command-line Parameters, not env vars ---
    # This runs as a Databricks Jobs "Python script" task. Rather than
    # relying on an "Environment variables" UI field I couldn't confirm
    # exists for this task type on serverless compute, this script
    # accepts its Lakebase connection details as command-line arguments —
    # set these in the Job task's well-documented "Parameters" field
    # (a JSON array of strings), e.g.:
    #   ["--lakebase-instance-name", "book-copilot-db",
    #    "--pguser", "you@yourcompany.com",
    #    "--pgdatabase", "databricks_postgres"]
    # If you're running this as a notebook instead (see DEPLOYMENT.md
    # Step 2's alternative path), just set os.environ directly in a cell
    # before this file's code runs and skip passing any arguments here —
    # argparse defaults fall back to whatever's already in os.environ.
    parser = argparse.ArgumentParser(description="Harvest books from Open Library into Lakebase")
    parser.add_argument(
        "--lakebase-instance-name",
        default=os.environ.get("LAKEBASE_INSTANCE_NAME"),
        help="Lakebase project name (from DEPLOYMENT.md Step 1)",
    )
    parser.add_argument(
        "--pguser",
        default=os.environ.get("PGUSER"),
        help="Your Databricks login email",
    )
    parser.add_argument(
        "--pgdatabase",
        default=os.environ.get("PGDATABASE", "databricks_postgres"),
        help="Lakebase database name (default: databricks_postgres)",
    )
    # argparse errors on unrecognized args, which breaks notebook execution
    # (Databricks injects its own kernel args). parse_known_args() ignores
    # anything it doesn't recognize instead of crashing.
    args, _unknown = parser.parse_known_args()

    if args.lakebase_instance_name:
        os.environ["LAKEBASE_INSTANCE_NAME"] = args.lakebase_instance_name
    if args.pguser:
        os.environ["PGUSER"] = args.pguser
    os.environ["PGDATABASE"] = args.pgdatabase

    logger.info(
        "Lakebase target: instance=%s, user=%s, database=%s",
        os.environ.get("LAKEBASE_INSTANCE_NAME"),
        os.environ.get("PGUSER"),
        os.environ.get("PGDATABASE"),
    )

    # On a Databricks notebook, `spark` already exists as a global — this
    # getOrCreate() is only exercised when running as a plain script.
    try:
        spark  # noqa: F821 — intentionally checking for the notebook global
    except NameError:
        spark = SparkSession.builder.appName("book-copilot-harvest").getOrCreate()
    n = run(spark)
    logger.info("Harvest complete: %d books upserted.", n)
