"""
openalex.py — OpenAlex API client.

Used to discover papers that *cite* core papers (Level-2-In / forward citations),
which CrossRef does not provide.
"""

import re
import time
import requests
from urllib.parse import quote


def _ua(email: str) -> str:
    return f"LitNetwork/1.0 (mailto:{email})" if email else "LitNetwork/1.0"


def _get(url: str, params: dict, email: str, timeout: int) -> dict:
    """GET wrapper that injects the mailto parameter for the polite pool."""
    if email:
        params = {**params, "mailto": email}
    r = requests.get(url, params=params, headers={"User-Agent": _ua(email)}, timeout=timeout)
    r.raise_for_status()
    return r.json()


# ── DOI → OpenAlex Work ID ────────────────────────────────────────────────────

def get_work_id(doi: str, email: str = "", timeout: int = 20) -> str | None:
    """
    Resolve a DOI to an OpenAlex Work ID (e.g. 'W1234567890').
    Returns None if the DOI is not indexed in OpenAlex.
    """
    url = (
        f"https://api.openalex.org/works/"
        f"https://doi.org/{quote(doi, safe='/:;()@!$&*+,=.-_~%')}"
    )
    try:
        data = _get(url, {}, email, timeout)
        raw_id = data.get("id", "")
        return raw_id.replace("https://openalex.org/", "") or None
    except Exception:
        return None


# ── Forward citation retrieval ────────────────────────────────────────────────

def get_citing_papers(
    work_id: str,
    since_date: str | None = None,
    email: str = "",
    delay: float = 0.5,
    timeout: int = 20,
) -> list[dict]:
    """
    Return all OpenAlex works that cite `work_id`, paginating with cursors.

    Parameters
    ----------
    work_id    : OpenAlex Work ID, e.g. 'W1234567890'
    since_date : ISO date string 'YYYY-MM-DD'; if None, returns all-time results
    email      : for polite pool
    delay      : seconds between paginated requests
    timeout    : per-request timeout

    Returns list of raw OpenAlex work dicts with the fields:
        id, doi, title, authorships, publication_date, primary_location
    """
    filter_str = f"cites:{work_id}"
    if since_date:
        filter_str += f",from_publication_date:{since_date}"

    results, cursor = [], "*"
    while True:
        try:
            data = _get(
                "https://api.openalex.org/works",
                {
                    "filter":   filter_str,
                    "per-page": 200,
                    "cursor":   cursor,
                    "select":   "id,doi,title,authorships,publication_date,primary_location",
                },
                email,
                timeout,
            )
        except Exception as e:
            print(f"    ⚠ OpenAlex pagination error for {work_id}: {e}")
            break

        batch = data.get("results", [])
        results.extend(batch)
        cursor = data.get("meta", {}).get("next_cursor")
        if not cursor or not batch:
            break
        time.sleep(delay)

    return results


# ── Paper formatting ──────────────────────────────────────────────────────────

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
