"""
mcp_server/book_mcp_server.py

MCP server exposing book-recommendation tools, built with FastMCP and
deployed as its own Databricks App (streamable-HTTP transport), matching
the mcp_server/alpaca_mcp_server.py pattern from Day 3.

Deployed separately from app/ (the human-facing web app) so the agent's
tool surface can be versioned, scaled, and debugged independently of the
web frontend. Both point at the same Lakebase database.

Tool functions here are intentionally thin: parse/validate arguments,
call book_broker.py, translate exceptions into clean error dicts (never
let a raw stack trace reach the agent — the Day 3 spec calls this out
explicitly as what "good" looks like). All actual logic lives in the
broker module.
"""

import logging

from fastmcp import FastMCP

from mcp_server import book_broker as broker

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

mcp = FastMCP("book-copilot")


@mcp.tool()
def search_books(query: str, top_k: int = 5) -> dict:
    """
    Semantic search over the book catalog by theme, mood, or plot description.

    Use this for open-ended discovery queries where the user describes
    what they want in their own words rather than naming a specific book
    or asking for a personalized recommendation tied to their reading
    history (for that, use recommend_books instead).

    Args:
        query: free-text description of what the user wants, e.g.
            "a slow-burn mystery set in a small coastal town".
        top_k: number of results to return (1-20, default 5).

    Returns:
        {"results": [{"book_id", "title", "author", "similarity", ...}]}
        or {"error": "..."} if the query is invalid or the catalog is empty.
    """
    try:
        results = broker.semantic_search(query, top_k=top_k)
        if not results:
            return {"results": [], "note": "No matches — the book catalog may not be synced/embedded yet."}
        return {"results": results}
    except ValueError as exc:
        return {"error": str(exc)}
    except Exception:
        logger.exception("search_books failed")
        return {"error": "search_books failed unexpectedly — see server logs."}


@mcp.tool()
def recommend_books(user_id: int, mood_or_taste: str, top_k: int = 5) -> dict:
    """
    Personalized recommendation: semantic search filtered against a
    specific user's reading history, so books they've already read or
    abandoned are never re-suggested. This is the tool's "reasoning" step
    beyond a raw catalog search — use this whenever the user is asking
    "what should I read" as opposed to "find me books about X."

    Args:
        user_id: the requesting user's numeric ID. If you don't know it,
            ask the user for their username first and do not guess a number.
        mood_or_taste: free-text description of what they're in the mood for.
        top_k: number of results to return (1-20, default 5).

    Returns:
        {"recommendations": [...], "excluded_already_read": <int>}
        or {"error": "..."} on failure (e.g. unknown user_id).
    """
    try:
        return broker.recommend_books(user_id, mood_or_taste, top_k=top_k)
    except broker.UserNotFoundError as exc:
        return {"error": str(exc)}
    except ValueError as exc:
        return {"error": str(exc)}
    except Exception:
        logger.exception("recommend_books failed")
        return {"error": "recommend_books failed unexpectedly — see server logs."}


@mcp.tool()
def compare_books(book_id_1: int, book_id_2: int) -> dict:
    """
    Fetch full descriptive detail for two books side by side, so the
    agent can compare them (tone, pacing, themes, length signals) in its
    own words. This tool returns raw source material only — it does not
    generate the comparison itself.

    Args:
        book_id_1: numeric book_id of the first book (from a prior
            search_books/recommend_books result).
        book_id_2: numeric book_id of the second book.

    Returns:
        {"book_1": {...}, "book_2": {...}} or {"error": "..."} if either
        book_id doesn't exist.
    """
    try:
        return broker.compare_books(book_id_1, book_id_2)
    except broker.BookNotFoundError as exc:
        return {"error": str(exc)}
    except Exception:
        logger.exception("compare_books failed")
        return {"error": "compare_books failed unexpectedly — see server logs."}


@mcp.tool()
def add_to_reading_list(user_id: int, book_id: int, status: str = "to_read") -> dict:
    """
    WRITE ACTION: add a book to a user's reading list, or update its
    status if it's already on the list.

    Args:
        user_id: the user's numeric ID.
        book_id: the book's numeric ID (from a prior search result).
        status: one of "to_read", "reading", "read", "abandoned".
            Defaults to "to_read".

    Returns:
        {"item_id", "status"} on success, or {"error": "..."} if the
        user_id/book_id don't exist or status is invalid.
    """
    try:
        return broker.add_to_reading_list(user_id, book_id, status)
    except (broker.UserNotFoundError, broker.BookNotFoundError, ValueError) as exc:
        return {"error": str(exc)}
    except Exception:
        logger.exception("add_to_reading_list failed")
        return {"error": "add_to_reading_list failed unexpectedly — see server logs."}


@mcp.tool()
def log_rating(user_id: int, book_id: int, rating: int, review_text: str = None) -> dict:
    """
    WRITE ACTION: record a 1-5 rating (and optional short review) for a
    book the user has finished. Automatically marks the book "read" on
    their list.

    Args:
        user_id: the user's numeric ID.
        book_id: the book's numeric ID.
        rating: integer from 1 to 5.
        review_text: optional short free-text review.

    Returns:
        {"rating_id", "rating"} on success, or {"error": "..."} if the
        rating is out of range or the user/book don't exist.
    """
    try:
        return broker.log_rating(user_id, book_id, rating, review_text)
    except ValueError as exc:
        return {"error": str(exc)}
    except Exception:
        logger.exception("log_rating failed")
        return {"error": "log_rating failed unexpectedly — see server logs."}


if __name__ == "__main__":
    # Streamable-HTTP transport, matching the Day 3 alpaca_mcp_server.py
    # deployment pattern for Databricks Apps.
    mcp.run(transport="streamable-http", host="0.0.0.0", port=8001)
