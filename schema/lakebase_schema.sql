-- ============================================================================
-- Book Copilot — Lakebase (Postgres) schema
-- ============================================================================
-- Run this once against your Lakebase database (via the SQL Editor, or
-- psql, or the init_db.py helper in common/). Safe to re-run: every
-- statement is idempotent (CREATE ... IF NOT EXISTS).
--
-- Design notes (say these out loud in an interview):
--   1. `books` holds the RAW unstructured text harvested from Open Library
--      (description, first_sentence, subjects). This is the source of truth.
--   2. `book_embeddings` is a SEPARATE table, not a column bolted onto
--      `books`. This mirrors the Day 2 pattern (ticker_news_documents /
--      ticker_news_embeddings): one book can produce multiple embedding
--      rows (one per chunk), and re-embedding with a new model version
--      never touches the source document table.
--   3. `list_items` and `ratings` are the OLTP-style transactional tables
--      (Day 1 pattern) — small rows, frequent single-row writes, exactly
--      what Lakebase (Postgres) is for, as opposed to Delta tables which
--      are optimized for large batch analytical writes.
--   4. `recommendations_log` exists so the agent has memory: it can check
--      "have I already suggested this book to this user" and avoid
--      repeating itself, and so a human can audit why the agent said
--      what it said.
-- ============================================================================

-- pgvector is pre-enabled on Lakebase instances, but this is safe to run.
CREATE EXTENSION IF NOT EXISTS vector;

-- ----------------------------------------------------------------------------
-- users
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS users (
    user_id     BIGSERIAL PRIMARY KEY,
    username    TEXT NOT NULL UNIQUE,
    email       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ----------------------------------------------------------------------------
-- books — the harvested, normalized Open Library records.
-- This is the "unstructured data" table: description / first_sentence /
-- subjects are free text, pulled straight from the API, embedded later.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS books (
    book_id             BIGSERIAL PRIMARY KEY,
    olid                TEXT NOT NULL UNIQUE,   -- Open Library work key, e.g. "OL45804W"
    title               TEXT NOT NULL,
    author              TEXT,
    first_publish_year  INTEGER,
    subjects            TEXT[],                 -- e.g. {"Science Fiction","Adventure"}
    description         TEXT,                   -- free text — main embedding source
    first_sentence      TEXT,                   -- free text — tone/pacing signal
    cover_url           TEXT,
    raw_payload         JSONB,                  -- full raw API response, for provenance/debugging
    synced_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_books_title ON books USING gin (to_tsvector('english', title));

-- ----------------------------------------------------------------------------
-- book_embeddings — one row per text chunk per book.
-- 384-dim because we use sentence-transformers/all-MiniLM-L6-v2, matching
-- the convention set in the Day 2 news-embeddings pipeline.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS book_embeddings (
    id           BIGSERIAL PRIMARY KEY,
    book_id      BIGINT NOT NULL REFERENCES books(book_id) ON DELETE CASCADE,
    chunk_index  INTEGER NOT NULL,
    chunk_text   TEXT NOT NULL,
    embedding    vector(384) NOT NULL,
    model_name   TEXT NOT NULL DEFAULT 'sentence-transformers/all-MiniLM-L6-v2',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (book_id, chunk_index)
);

-- HNSW index for fast approximate cosine search. Built with modest
-- parameters since Free Edition compute is limited — fine for a demo-sized
-- corpus (hundreds to low thousands of books).
CREATE INDEX IF NOT EXISTS idx_book_embeddings_hnsw
    ON book_embeddings
    USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- ----------------------------------------------------------------------------
-- list_items — a user's reading list. One row per (user, book) with a status.
-- This is the OLTP table the agent writes to on every "add this book" call.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS list_items (
    item_id     BIGSERIAL PRIMARY KEY,
    user_id     BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    book_id     BIGINT NOT NULL REFERENCES books(book_id) ON DELETE CASCADE,
    status      TEXT NOT NULL DEFAULT 'to_read'
                CHECK (status IN ('to_read', 'reading', 'read', 'abandoned')),
    added_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, book_id)
);

-- ----------------------------------------------------------------------------
-- ratings — a user's rating + optional short review, once they've read a book.
-- Review text is also embedding-eligible (stretch goal: embed reviews too,
-- so "find me books other users described as slow-burn" becomes possible).
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ratings (
    rating_id    BIGSERIAL PRIMARY KEY,
    user_id      BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    book_id      BIGINT NOT NULL REFERENCES books(book_id) ON DELETE CASCADE,
    rating       SMALLINT NOT NULL CHECK (rating BETWEEN 1 AND 5),
    review_text  TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, book_id)
);

-- ----------------------------------------------------------------------------
-- recommendations_log — every recommendation the agent has made.
-- Lets the agent avoid repeating itself and gives a human an audit trail
-- of "why did the agent suggest this."
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS recommendations_log (
    rec_id              BIGSERIAL PRIMARY KEY,
    user_id             BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    query_text          TEXT NOT NULL,
    recommended_book_id BIGINT NOT NULL REFERENCES books(book_id) ON DELETE CASCADE,
    reason              TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_list_items_user ON list_items(user_id);
CREATE INDEX IF NOT EXISTS idx_ratings_user ON ratings(user_id);
CREATE INDEX IF NOT EXISTS idx_rec_log_user ON recommendations_log(user_id);
