"""
crossref.py — CrossRef API client.

Provides BibTeX fetching, metadata retrieval, and reference-list extraction.
"""

import re
import time
import requests
from urllib.parse import quote

from .bib_utils import normalize


def _ua(email: str) -> str:
    return f"LitNetwork/1.0 (mailto:{email})" if email else "LitNetwork/1.0"


# ── JATS cleanup ──────────────────────────────────────────────────────────────

def clean_jats(text: str) -> str:
    """Strip JATS XML tags that CrossRef wraps abstracts in."""
    text = re.sub(r"<jats:[^>]+>", "", text)
    text = re.sub(r"</jats:[^>]+>", "", text)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\s+", " ", text).strip()


# ── API calls ─────────────────────────────────────────────────────────────────

def fetch_message(doi: str, email: str = "", timeout: int = 20) -> dict | None:
    """
    Fetch the CrossRef 'message' dict for a DOI.
    Returns None on 404 or any network/parse error.
    """
    url = f"https://api.crossref.org/works/{quote(doi, safe='/:;()@!$&*+,=.-_~%')}"
    try:
        r = requests.get(url, headers={"User-Agent": _ua(email)}, timeout=timeout)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json().get("message", {})
    except Exception as e:
        print(f"    ⚠ CrossRef error for {doi}: {e}")
        return None


def fetch_bibtex(
    doi: str,
    email: str = "",
    timeout: int = 20,
    max_retries: int = 3,
) -> str | None:
    """
    Fetch BibTeX directly from doi.org content negotiation.
    Returns raw BibTeX string starting with '@', or None on failure.
    """
    _safe = "/:;()@!$&'*+,=.-_~%"
    url = f"https://doi.org/{quote(doi, safe=_safe)}"
    for attempt in range(1, max_retries + 1):
        try:
            r = requests.get(
                url,
                headers={"Accept": "application/x-bibtex"},
                timeout=timeout,
                allow_redirects=True,
            )
            r.raise_for_status()
            text = r.text.strip()
            if text.startswith("@"):
                return text
            return None
        except requests.exceptions.HTTPError:
            return None
        except requests.exceptions.RequestException:
            if attempt < max_retries:
                time.sleep(2 ** attempt)
            else:
                return None
    return None


# ── Metadata helpers ──────────────────────────────────────────────────────────

def extract_meta(msg: dict) -> tuple[str, str, str]:
    """Pull (title, year, journal) from a CrossRef message dict."""
    titles  = msg.get("title", [])
    title   = titles[0] if titles else ""
    year    = ""
    issued  = msg.get("issued", {}).get("date-parts", [[]])
    if issued and issued[0]:
        year = str(issued[0][0])
    journal = ""
    for key in ("container-title", "institution", "publisher"):
        vals = msg.get(key, [])
        if vals:
            journal = vals[0] if isinstance(vals, list) else vals
            break
    return title, year, journal


def get_ref_dois(msg: dict) -> list[str]:
    """
    Return normalized DOIs from the reference list of a CrossRef message.
    Papers without resolvable DOIs in CrossRef are silently skipped.
    """
    out = []
    for ref in msg.get("reference", []):
        d = ref.get("DOI") or ref.get("doi")
        if d:
            out.append(normalize(d))
    return out
