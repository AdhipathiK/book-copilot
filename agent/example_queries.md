# Example queries — Book Copilot agent

Use these three (plus your own) as the "demonstrate the agent working"
evidence required in the submission. For each, paste a screenshot of the
agent's tool call + final answer from Agent Bricks' test/playground pane.

---

### 1. Open-ended discovery (expects `search_books`)

**User:** "I want something like Dune but shorter and less focused on military strategy."

**Expected flow:**
1. Agent calls `search_books(query="epic desert political intrigue, less military focus, shorter length", top_k=5)`.
2. Tool returns a ranked list of books with `similarity` scores and `chunk_text` snippets.
3. Agent picks 2-3 top matches and explains the choice in terms of tone/pacing
   (drawing on the returned `chunk_text`), not just "also sci-fi."

---

### 2. Personalized recommendation (expects `recommend_books`)

**User:** "I'm user_id 3. What should I read next?"

**Expected flow:**
1. Agent calls `recommend_books(user_id=3, mood_or_taste="<agent asks a clarifying mood question first, or infers from context>", top_k=5)`.
2. Tool excludes any book already marked `read`/`abandoned` for user 3 and
   returns `excluded_already_read` + `recommendations`.
3. Agent surfaces the recommendations and mentions it skipped books already
   finished.

*(Note: if the user gives no mood/taste at all, a well-behaved agent should
ask one clarifying question — "any particular mood, or should I just
surprise you?" — rather than calling the tool with an empty string.)*

---

### 3. Direct comparison (expects `compare_books`)

**User:** "How does book_id 12 compare to book_id 47?"

**Expected flow:**
1. Agent calls `compare_books(book_id_1=12, book_id_2=47)`.
2. Tool returns full description/subjects/first_sentence for both.
3. Agent writes a comparison paragraph grounded only in the returned text
   — no outside knowledge about the books injected.

---

### 4. Write action (expects `add_to_reading_list` then optionally `log_rating`)

**User:** "Add book_id 12 to my list, I'm user_id 3." → later → "I finished it, give it 4 stars, review: 'faster pace than I expected.'"

**Expected flow:**
1. First turn: agent calls `add_to_reading_list(user_id=3, book_id=12, status="to_read")`.
2. Second turn: agent calls `log_rating(user_id=3, book_id=12, rating=4, review_text="faster pace than I expected.")`.
3. Agent confirms both actions in plain language, does not re-recommend
   the same book afterward.

---

### Failure-mode check (worth including in your screenshots)

**User:** "What should I read next?" (no user_id given)

**Expected flow:** agent asks for the username/user_id instead of guessing
one — this demonstrates the guardrail in the system prompt is actually
working, not just written down.
