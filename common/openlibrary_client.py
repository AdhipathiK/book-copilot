"""
common/openlibrary_client.py

Client for the Open Library API (https://openlibrary.org/developers/api).
No API key, no login, no rate-limit key required — Open Library asks only
that you send a descriptive User-Agent, which we do below.

Mirrors the shape of massive_client.py / weather_client.py from the
Day 2/3 reference apps: a thin HTTP layer + a normalize_*() function that
turns a raw API response into the exact dict shape our `books` table
expects. Keeping normalization here (not inline in the Flask route or the
Spark job) means both can reuse the identical logic.
"""

import logging
import time
from typing import Optional

import requests

logger = logging.getLogger(__name__)

BASE_URL = "https://openlibrary.org"
COVERS_URL = "https://covers.openlibrary.org/b"

# Open Library explicitly asks third-party clients to identify themselves.
# Replace the email with your own contact info before deploying for real.
HEADERS = {"User-Agent": "BookCopilotCapstone/1.0 (contact: student@example.com)"}

REQUEST_TIMEOUT = 10  # seconds
RETRY_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 1.5


def _get(url: str, params: dict = None) -> dict:
    """
    GET with basic retry/backoff. Open Library is generally reliable but
    a capstone demo failing mid-presentation because of one dropped
    request is an avoidable embarrassment — hence the retry loop.
    """
    last_exc = None
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            resp = requests.get(url, params=params, headers=HEADERS, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as exc:
            last_exc = exc
            logger.warning("Open Library request failed (attempt %d/%d): %s", attempt, RETRY_ATTEMPTS, exc)
            if attempt < RETRY_ATTEMPTS:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
    raise RuntimeError(f"Open Library request failed after {RETRY_ATTEMPTS} attempts: {last_exc}")


def search_books(query: str, limit: int = 20) -> list[dict]:
    """
    Search Open Library's /search.json endpoint.

    `query` can be a free-text search ("dune"), or a field-scoped search
    Open Library supports natively, e.g. "subject:fantasy".

    Returns the raw `docs` list from the API response (not yet normalized —
    call normalize_search_doc() per item before writing to Lakebase).
    """
    data = _get(f"{BASE_URL}/search.json", params={"q": query, "limit": limit})
    return data.get("docs", [])


def get_work_details(work_key: str) -> Optional[dict]:
    """
    Fetch full details for a single work, e.g. work_key="/works/OL45804W".
    The search endpoint doesn't always return `description` or
    `first_sentence` — those live on the work detail endpoint, which is why
    harvesting is a two-step process for high-quality unstructured text.
    """
    try:
        return _get(f"{BASE_URL}{work_key}.json")
    except RuntimeError:
        logger.warning("Could not fetch work details for %s, skipping", work_key)
        return None


def _extract_description(work_detail: dict) -> str:
    """Open Library returns `description` as either a plain string or a
    {'type': '/type/text', 'value': '...'} dict, depending on the record.
    Normalize to a plain string."""
    desc = work_detail.get("description") if work_detail else None
    if isinstance(desc, dict):
        return desc.get("value", "")
    return desc or ""


def normalize_search_doc(doc: dict, fetch_details: bool = True) -> dict:
    """
    Turn one raw /search.json `docs[]` entry into the exact dict shape
    the `books` table expects. This is the single source of truth for
    "what does a normalized book record look like" — both the Spark
    harvesting job and any ad-hoc script should call this function rather
    than re-implementing the mapping.

    Args:
        doc: one entry from search_books()'s returned list.
        fetch_details: if True, makes a second API call per book to pull
            `description` and `first_sentence` (richer unstructured text).
            Set False for faster, shallower harvests.

    Returns:
        dict matching books table columns (minus book_id/synced_at, which
        the database assigns).
    """
    work_key = doc.get("key")  # e.g. "/works/OL45804W"
    olid = work_key.rsplit("/", 1)[-1] if work_key else None

    description = ""
    first_sentence = ""
    if fetch_details and work_key:
        detail = get_work_details(work_key)
        description = _extract_description(detail)
        fs = detail.get("first_sentence") if detail else None
        if isinstance(fs, dict):
            first_sentence = fs.get("value", "")
        elif isinstance(fs, list) and fs:
            first_sentence = fs[0] if isinstance(fs[0], str) else fs[0].get("value", "")
        elif isinstance(fs, str):
            first_sentence = fs

    cover_id = doc.get("cover_i")
    cover_url = f"{COVERS_URL}/id/{cover_id}-L.jpg" if cover_id else None

    return {
        "olid": olid,
        "title": doc.get("title", "Untitled"),
        "author": ", ".join(doc.get("author_name", [])) or None,
        "first_publish_year": doc.get("first_publish_year"),
        "subjects": (doc.get("subject") or [])[:20],  # cap to keep rows sane
        "description": description,
        "first_sentence": first_sentence,
        "cover_url": cover_url,
        "raw_payload": doc,
    }


if __name__ == "__main__":
    # Manual smoke test: `python common/openlibrary_client.py`
    logging.basicConfig(level=logging.INFO)
    results = search_books("subject:science_fiction", limit=3)
    for r in results:
        print(normalize_search_doc(r, fetch_details=True)["title"])
