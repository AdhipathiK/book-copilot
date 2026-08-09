# Book Copilot

A global reading assistant: describe a mood or taste, get semantically
matched book recommendations (via Open Library data + pgvector embeddings),
track a reading list, and let an AI agent do the searching, comparing, and
list-management for you through natural language.

Built across three assignments' worth of requirements — Day 1 (Lakebase +
Databricks App), Day 2 (unstructured data → vector search → REST API), and
Day 3 (MCP server + Agent Bricks agent) — unified into one project instead
of three disconnected exercises.

## Requirement checklist

| Requirement | Where |
|---|---|
| Spark data pipeline | `notebooks/01_harvest_books.ipynb` (run this one — see below) |
| Third-party API | Open Library API (free, no key) |
| Unstructured data processing | book descriptions/first-sentences/subjects, chunked + embedded |
| Databricks App with frontend | `app/` (Flask + server-rendered HTML) |
| AI agent with read/write tools | `mcp_server/` + Agent Bricks (`agent/`) |
| Two related Lakebase tables (Day 1) | `users` ↔ `list_items`, `books` ↔ `ratings`, six tables total, see ERD |
| Sample data (Day 1) | `notebooks/03_seed_demo_data.ipynb` |
| Vector search REST endpoint (Day 2) | `POST /books/search` in `app/app.py` |
| MCP server, ≥3 tools (Day 3) | `mcp_server/book_mcp_server.py` — 5 tools |
| No hardcoded secrets | credentials injected by Databricks Apps' Lakebase resource attachment; see `common/lakebase.py` |

## Which files to actually run

`notebooks/` has TWO versions of each pipeline step:
- **`01_harvest_books.ipynb`, `02_ingest_book_embeddings.ipynb`, `03_seed_demo_data.ipynb`** —
  real Jupyter notebooks. Import these into Databricks and they render as actual notebooks with
  cells. **Use these** — see `DEPLOYMENT.md`.
- **`harvest_books_spark.py`, `ingest_book_embeddings.py`, `seed_demo_data.py`** — the same logic
  as plain `.py` scripts, meant for running as a scheduled Job (Jobs & Pipelines → Python script
  task type) later, once you're past initial setup and want this to run unattended. Credentials
  for these come from Job **Parameters** (command-line args), not notebook cells.

## Diagrams

- `diagrams/architecture.mermaid` — full system: Spark harvest → Lakebase →
  the two Databricks Apps (web app, MCP server) → Agent Bricks.
- `diagrams/erd.mermaid` — all six tables and their foreign keys.
- `diagrams/agent_query_flowchart.mermaid` — how a single user query gets
  routed to a tool, through pgvector, and back to an answer.

Render these at https://mermaid.live if your viewer doesn't support
`.mermaid` files natively, or paste into a GitHub markdown file (GitHub
renders mermaid code blocks inline).

## Project layout

```
book-copilot/
├── schema/lakebase_schema.sql       # all DDL, run once
├── common/
│   ├── lakebase.py                  # shared Postgres connection helper
│   ├── openlibrary_client.py        # API client + normalization
│   └── embeddings.py                # model loading, chunking, pgvector search
├── notebooks/
│   ├── harvest_books_spark.py       # Spark pipeline (harvest + clean)
│   ├── ingest_book_embeddings.py    # psycopg2 embedding pipeline
│   └── seed_demo_data.py            # demo users + sample data
├── app/                              # Databricks App #1: web frontend
│   ├── app.py                        # Flask: HTML pages + REST API
│   ├── templates/, static/
│   ├── requirements.txt, app.yaml
├── mcp_server/                       # Databricks App #2: agent's tools
│   ├── book_mcp_server.py            # FastMCP tool definitions
│   ├── book_broker.py                # DB logic (kept out of tool functions)
│   ├── requirements.txt, app.yaml
├── agent/
│   ├── system_prompt.md              # paste into Agent Bricks
│   └── example_queries.md            # demo queries + expected tool routing
├── DEPLOYMENT.md
└── README.md                         # this file
```

## Why this differentiates itself from a generic "recommender" clone

Most book recommenders (and the Movie Night Planner this project is
structurally modeled on) match on genre/subject tags. This one embeds
`description + first_sentence + subjects` together specifically so that
**tone and pacing** are part of the similarity signal, not just genre —
see `build_embedding_text()` in `common/embeddings.py` for the reasoning.
A query like "something like Dune but shorter and less military" needs
that signal; a pure subject-tag lookup can't answer it.

## Local testing (without deploying)

```bash
pip install -r app/requirements.txt --break-system-packages
export PGHOST=... PGDATABASE=... PGUSER=... PGPASSWORD=...
python common/lakebase.py          # applies schema, sanity-checks connection
python notebooks/harvest_books_spark.py     # requires a local Spark install
python notebooks/ingest_book_embeddings.py
python notebooks/seed_demo_data.py
python app/app.py                  # serves on localhost:8000
```

## Reflection

**What was the most difficult part?**
Keeping the write path consistent across three entry points (the human
web UI, the agent's MCP tools, and the on-demand sync endpoint) without
duplicating logic. The fix was pushing all database logic into `common/`
and `mcp_server/book_broker.py` so the Flask routes and the MCP tools are
both thin callers of the same functions, rather than each reimplementing
"what does adding a book to a list actually mean."

**How is Lakebase different from storing this data in a traditional
analytics table (e.g. a Delta table)?**
Delta tables are built for large batch writes and analytical scans —
appending millions of rows, then running big aggregate queries over them.
Lakebase is Postgres: it's built for many small, frequent, single-row
transactions with immediate read-after-write consistency — exactly what
"user clicks a button, one row changes, the page must show that change
on refresh" requires. Trying to do this app's write pattern (one status
update at a time) against a Delta table would mean dealing with small-file
problems and no real transactional guarantees; trying to do Delta's job
(scan-heavy analytics over huge volumes) against Lakebase would be slow
and expensive by comparison. They're not competing options — they're
suited to different halves of a system, which is why `book_embeddings`
(read-heavy, vector search) and `list_items` (write-heavy, transactional)
both live comfortably in Lakebase here, but a genuinely large-scale
"analyze every rating ever left" workload would belong in Delta instead.

**What feature would you add next?**
Embed review text too (not just book descriptions), so a query like "find
books other readers described as a slow burn" becomes possible — this
needs a second embedding table keyed on `rating_id` rather than `book_id`,
and a decision about how to weight a book's own description against
aggregated reader sentiment when ranking results.
