# Deployment Guide — Databricks Free Edition

This assumes you already have a Free Edition workspace
(https://www.databricks.com/try-databricks — signup creates a workspace
immediately, no credit card). Free Edition is serverless-only and
quota-limited — fine for this project, but be aware there's no dedicated
cluster sizing to tune and no SLA.

**Note on Lakebase naming:** as of March 2026, Databricks stopped allowing
new "Provisioned" Lakebase instances — new projects use "Lakebase
Autoscaling" (branch/project model, scale-to-zero). These steps use the
Autoscaling flow. If your workspace still shows "Provisioned" as an
option, the same steps apply, just with instance-based naming instead of
project/branch naming.

---

## Step 1 — Create your Lakebase database

1. In the workspace, click the app switcher (top left) → **Lakebase Postgres**.
2. Click **Create database** (Autoscaling). Give it a name, e.g. `book-copilot-db`.
3. Note the project/branch/database name — you'll select these when
   attaching the resource to your Apps in Step 4.
4. Open the **SQL Editor** against this database and run the full contents
   of `schema/lakebase_schema.sql`. This creates all six tables plus the
   pgvector extension and the HNSW index. It's idempotent — safe to
   re-run if you change the schema later.

## Step 2 — Run the Spark harvest job

**Use the notebook, not the `.py` file.** `notebooks/01_harvest_books.ipynb` is a real Jupyter
notebook — Databricks imports `.ipynb` files directly as notebooks with actual cells, so you can
just click through and run them top to bottom, no shell exports, no Job Parameters fields. (The
`.py` versions of these scripts still exist alongside the notebooks for running as scheduled Jobs
later, but for getting this working the first time, use the notebook.)

1. Upload the project folder to your workspace (Repos → add repo, or Workspace → import files —
   easiest: push this repo to GitHub first, then **Repos → Add Repo** to clone it into the
   workspace; Free Edition includes Git integration).
2. Open `notebooks/01_harvest_books.ipynb` — Databricks will render it as a normal notebook with
   markdown and code cells.
3. In **Cell 2** (marked "EDIT THIS"), replace the placeholder values with your actual Lakebase
   project name and Databricks login email. The cell prints them back and has an `assert` that
   stops you if you forgot to edit the email — don't skip past that check.
4. Run every cell top to bottom (**Run All**, or step through one at a time to watch each stage).
   It will:
   - Call the Open Library API for ~8 seed subject queries, concurrently,
     via a plain Python `ThreadPoolExecutor` on the driver. **This step
     does not use RDDs, `sparkContext`, or a UDF** — serverless compute
     blocks all three for exactly this kind of work (RDDs/SparkContext
     are unsupported outright, and UDFs on serverless cannot make
     network calls at all). If you see
     `JVM_ATTRIBUTE_NOT_SUPPORTED: SparkContext is not supported on
     serverless compute`, you're looking at an older version of this
     script — the current version avoids that API entirely.
   - Land the harvested rows as a Spark DataFrame (`spark.createDataFrame`,
     which serverless does support) and clean/dedupe them using the
     DataFrame API — this is the actual Spark "pipeline" step.
   - Write the result into `books` via psycopg2 (NOT `spark.write.jdbc` —
     see the module docstring for why; this is a separate, unrelated
     reason from the serverless restrictions above).
4. Confirm data landed: `SELECT count(*) FROM books;` in the SQL Editor
   (the notebook's last cell already does this check for you).
   You should see roughly 100-200 rows depending on API overlap.

## Step 3 — Run the embedding ingestion notebook

Same pattern: open `notebooks/02_ingest_book_embeddings.ipynb`, edit Cell 2 with your credentials
(same values as notebook 01), run all cells top to bottom.

1. If Cell 4 errors on missing `sentence-transformers`, run the commented-out `%pip install` line
   at the top of that cell, then `%restart_python`, then re-run from Cell 4 onward.
2. This chunks each book's description/first_sentence/subjects, embeds
   with `sentence-transformers/all-MiniLM-L6-v2`, and writes into
   `book_embeddings` via `psycopg2.extras.execute_values` with an explicit
   `::vector` cast.
3. Confirm: `SELECT count(*) FROM book_embeddings;` should be roughly
   equal to (or slightly more than, if any books needed multiple chunks)
   the row count in `books`.
4. (Optional but recommended) Open and run `notebooks/03_seed_demo_data.ipynb`
   to create two demo users with sample list items and ratings, so your
   screenshots and agent demo aren't working against an empty account.

## Step 4 — Deploy the web app (Databricks App #1)

1. App switcher → **Apps** → **Create app**.
2. Choose **Custom** (not a template), point it at the `app/` folder of
   this repo (or upload it directly).
3. In **App resources**, click **+ Add resource → Database**, select
   Lakebase Autoscaling, and pick the project/branch/database you created
   in Step 1. Permission: "Can connect and create." This is what injects
   `PGHOST`/`PGDATABASE`/`PGUSER`/`PGPASSWORD` into the app's environment
   automatically — you never type a connection string anywhere.
4. Deploy. Databricks Apps installs `app/requirements.txt` and runs the
   command in `app/app.yaml`.
5. Once running, open the app URL. You should see the Book Copilot home
   page listing your demo users (if you ran Step 3's seed script).

## Step 5 — Deploy the MCP server (Databricks App #2)

1. App switcher → **Apps** → **Create app** again — this is a SEPARATE
   app from Step 4.
2. Point it at the `mcp_server/` folder.
3. Attach the **same** Lakebase database resource (same project/branch/
   database as Step 4) — both apps must read and write the identical
   tables.
4. Deploy. Note the app's URL — you'll register this as an external MCP
   tool in the next step.

## Step 6 — Register the agent (Agent Bricks)

1. App switcher → **Agent Bricks** (or **Agents** depending on your
   workspace's current nav — this has moved around; if you don't see it,
   check the workspace's AI/ML section).
2. Create a new agent, name it `book-copilot`.
3. Under **External tools / MCP**, add your MCP server's deployed URL
   from Step 5 as an external MCP server.
4. Paste the contents of `agent/system_prompt.md` into the agent's system
   prompt field.
5. Save and open the agent's test/playground pane.
6. Run through the four example queries in `agent/example_queries.md`.
   Screenshot each tool call + final answer — this is your submission
   evidence.

## Step 7 — Verify everything end-to-end

- [ ] Web app loads, shows existing users
- [ ] Can create a new user
- [ ] Semantic search (`/books/search`) returns ranked results with
      similarity scores
- [ ] Can add a book to a list, change its status, remove it
- [ ] Can add a rating — confirm it flips the list item to "read"
- [ ] Refresh the page — all changes persisted (this is the actual point
      of using Lakebase instead of hardcoded data)
- [ ] Agent correctly routes to `search_books` vs `recommend_books` based
      on phrasing
- [ ] Agent refuses to guess a `user_id` it wasn't given
- [ ] A deliberately bad tool call (e.g. rating = 9) returns a clean error,
      not a stack trace, and the agent relays it in plain language

## Known limitations (be upfront about these — don't oversell)

- Because serverless compute disallows RDDs/SparkContext and blocks UDFs
  from making network calls, the Open Library harvesting itself is NOT
  distributed Spark work — it's plain Python threading on the driver.
  Spark is genuinely used for the clean/dedupe transformation step only.
  On classic (non-serverless) compute with dedicated access mode, you
  could push the harvest into a UDF or RDD instead for true distributed
  fetching — a fair thing to mention as "what I'd change with a paid
  tier" if asked.
- The Spark harvest step collects results to the driver before writing;
  fine at hundreds-to-low-thousands of rows, would need a different write
  strategy (e.g. a proper Postgres bulk-load path, or partitioned
  psycopg2 writers) at real production data volumes.
- No authentication on the web app or the REST API — anyone with the app
  URL can read/write any user's data. Fine for a class demo, not fine to
  actually launch without adding auth.
- Free Edition serverless compute cold-starts add a few seconds of
  latency on the first request after idle — expected behavior, not a bug,
  worth mentioning if it comes up in a demo.
- The HNSW index parameters (`m=16, ef_construction=64`) are reasonable
  defaults, not tuned — at a larger corpus you'd want to benchmark index
  build time vs. query recall and adjust.
