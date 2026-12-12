"""
openalex.py — OpenAlex API client.

Used to discover papers that *cite* core papers (Level-2-In / forward citations),
which CrossRef does not provide.
"""

import os
import re
import time
import requests
from urllib.parse import quote


# API key (free, https://openalex.org/settings/api). Since 2026 OpenAlex requires one for
# real use: without it the daily budget is tiny and cursor pagination can be refused.
# Set via config.OPENALEX_API_KEY or the OPENALEX_API_KEY environment variable.
API_KEY = os.environ.get("OPENALEX_API_KEY", "")

_BLOCK_SECONDS = 600
_blocked_until = 0.0
_block_reason = ""


def _ua(email: str) -> str:
    return f"LitNetwork/1.0 (mailto:{email})" if email else "LitNetwork/1.0"


def blocked() -> str:
    """Non-empty reason while OpenAlex calls are paused (quota exhausted / bad key)."""
    return _block_reason if time.time() < _blocked_until else ""


def reset_block() -> None:
    global _blocked_until, _block_reason
    _blocked_until, _block_reason = 0.0, ""


def _block(reason: str) -> None:
    global _blocked_until, _block_reason
    if not blocked():
        print(f"\n    ⛔ OpenAlex: {reason}")
    _blocked_until, _block_reason = time.time() + _BLOCK_SECONDS, reason


def _error_text(r) -> str:
    try:
        j = r.json()
        return str(j.get("message") or j.get("error") or "")[:200]
    except Exception:
        return (r.text or "")[:200]


def _retry_get(url: str, params: dict, email: str, timeout: int, retries: int = 3):
    """
    GET JSON with backoff on transient errors. Returns (json|None, status) with status
    "ok" | "not_found" | "error". While the daily budget is exhausted or the API key is
    rejected, calls return "error" immediately (no network) so the caller's retry
    bookkeeping can pick them up on a later run.
    """
    if blocked():
        return None, "error"
    headers = {"User-Agent": _ua(email)}
    if API_KEY:
        headers["Authorization"] = f"Bearer {API_KEY}"
    for attempt in range(1, retries + 1):
        try:
            if email:
                params = {**params, "mailto": email}
            r = requests.get(url, params=params, headers=headers, timeout=timeout)
            if r.status_code == 404:
                return None, "not_found"
            if r.status_code in (401, 403):
                _block(f"HTTP {r.status_code} ({_error_text(r) or 'forbidden'}). "
                       + ("Your API key was rejected; check OPENALEX_API_KEY."
                          if API_KEY else
                          "No API key is set. Get a free one at https://openalex.org/settings/api "
                          "and put it in config.OPENALEX_API_KEY."))
                return None, "error"
            if r.status_code == 429:
                txt = _error_text(r)
                low = txt.lower()
                if "credit" in low or "budget" in low or "quota" in low or "daily" in low:
                    _block("daily budget used up (" + (txt or "HTTP 429") + "). It resets at midnight UTC; "
                           + ("a free API key raises it 10×." if not API_KEY else
                              "check usage at https://api.openalex.org/rate-limit?api_key=YOUR_KEY"))
                    return None, "error"
                ra = r.headers.get("Retry-After", "")
                time.sleep(min(int(ra), 30) if ra.isdigit() else 2 ** attempt)
                if attempt == retries:
                    _block("rate limit (HTTP 429) persisted after retries. " + txt)
                continue
            if r.status_code in (408, 425, 500, 502, 503, 504):
                raise requests.exceptions.RequestException(f"HTTP {r.status_code}")
            r.raise_for_status()
            return r.json(), "ok"
        except requests.exceptions.HTTPError:
            return None, "not_found"
        except (requests.exceptions.RequestException, ValueError):
            if attempt < retries:
                time.sleep(2 ** attempt)
    return None, "error"


def get_work_id_ex(doi: str, email: str = "", timeout: int = 20) -> tuple[str | None, str]:
    """(work_id, status) with status "ok" | "not_found" | "error"."""
    url = (f"https://api.openalex.org/works/"
           f"https://doi.org/{quote(doi, safe='/:;()@!$&*+,=.-_~%')}")
    data, status = _retry_get(url, {}, email, timeout)
    if status != "ok":
        return None, status
    wid = data.get("id", "").replace("https://openalex.org/", "")
    return (wid, "ok") if wid else (None, "not_found")


def get_work_id(doi: str, email: str = "", timeout: int = 20) -> str | None:
    """Backward-compatible wrapper."""
    return get_work_id_ex(doi, email, timeout)[0]


def get_citing_papers_ex(
    work_id: str,
    since_date: str | None = None,
    email: str = "",
    delay: float = 0.5,
    timeout: int = 20,
) -> tuple[list[dict], bool]:
    """
    All OpenAlex works citing `work_id` (cursor-paginated, with retries).
    Returns (results, complete). complete=False means a page failed after
    retries, so `results` is only partial and the query should be repeated.
    """
    filter_str = f"cites:{work_id}"
    if since_date:
        filter_str += f",from_publication_date:{since_date}"

    results, cursor = [], "*"
    while True:
        data, status = _retry_get(
            "https://api.openalex.org/works",
            {"filter": filter_str, "per-page": 200, "cursor": cursor,
             "select": "id,doi,title,authorships,publication_date,primary_location"},
            email, timeout,
        )
        if status != "ok":
            print(f"    ⚠ OpenAlex pagination error for {work_id} ({status})"
                  + (f": {blocked()}" if blocked() else ""))
            return results, False
        batch = data.get("results", [])
        results.extend(batch)
        cursor = data.get("meta", {}).get("next_cursor")
        if not cursor or not batch:
            return results, True
        time.sleep(delay)


def get_citing_papers(work_id: str, since_date: str | None = None, email: str = "",
                      delay: float = 0.5, timeout: int = 20) -> list[dict]:
    """Backward-compatible wrapper (drops the completeness flag)."""
    return get_citing_papers_ex(work_id, since_date, email, delay, timeout)[0]


def format_paper(p: dict) -> dict:
    """
    Normalize an OpenAlex work dict into a compact metadata dict suitable
    for display, BibTeX stub generation, and state tracking.
    """
    authors = p.get("authorships", [])
    names   = [a["author"]["display_name"] for a in authors[:3] if a.get("author")]
    if len(authors) > 3:
        names.append("et al.")

    source = (p.get("primary_location") or {}).get("source") or {}
    venue  = source.get("display_name", "unknown venue")

    raw_doi = p.get("doi") or ""
    doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", raw_doi, flags=re.IGNORECASE).lower()

    oa_id = (p.get("id") or "").replace("https://openalex.org/", "")

    return {
        "title":   p.get("title") or "No title",
        "authors": ", ".join(names),
        "date":    p.get("publication_date") or "",
        "venue":   venue,
        "doi":     doi,
        "oa_id":   oa_id,
        # canonical unique identifier for state tracking:
        "uid":     doi if doi else oa_id,
        # human-readable URL:
        "url":     p.get("doi") or p.get("id") or "",
    }
