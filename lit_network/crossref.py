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

_TRANSIENT = {408, 425, 429, 500, 502, 503, 504}


def fetch_message_ex(doi: str, email: str = "", timeout: int = 20,
                     max_retries: int = 3) -> tuple[dict | None, str]:
    """
    Fetch the CrossRef 'message' dict for a DOI, retrying transient failures.
    Returns (msg, status) with status in:
      "ok"         msg is the message dict
      "not_found"  CrossRef definitively has no record (404 / other 4xx)
      "error"      network error / timeout / 429 / 5xx after all retries
    """
    url = f"https://api.crossref.org/works/{quote(doi, safe='/:;()@!$&*+,=.-_~%')}"
    reason = ""
    for attempt in range(1, max_retries + 1):
        try:
            r = requests.get(url, headers={"User-Agent": _ua(email)}, timeout=timeout)
            if r.status_code == 404:
                return None, "not_found"
            if r.status_code in _TRANSIENT:
                reason = f"HTTP {r.status_code}"
                ra = r.headers.get("Retry-After", "")
                wait = int(ra) if ra.isdigit() else 2 ** attempt
            elif r.status_code >= 400:
                return None, "not_found"
            else:
                return r.json().get("message", {}), "ok"
        except (requests.exceptions.RequestException, ValueError) as e:
            reason = type(e).__name__
            wait = 2 ** attempt
        if attempt < max_retries:
            time.sleep(min(wait, 30))
    print(f"    ⚠ CrossRef error for {doi}: {reason}")
    return None, "error"


def fetch_message(doi: str, email: str = "", timeout: int = 20) -> dict | None:
    """Backward-compatible wrapper: message dict, or None on 404/any error."""
    return fetch_message_ex(doi, email, timeout)[0]


def fetch_bibtex_ex(doi: str, email: str = "", timeout: int = 20,
                    max_retries: int = 3) -> tuple[str | None, str]:
    """
    Fetch BibTeX from doi.org content negotiation.
    Returns (bibtex, status): "ok" | "not_found" (permanent) | "error" (transient).
    """
    _safe = "/:;()@!$&'*+,=.-_~%"
    url = f"https://doi.org/{quote(doi, safe=_safe)}"
    for attempt in range(1, max_retries + 1):
        try:
            r = requests.get(url, headers={"Accept": "application/x-bibtex"},
                             timeout=timeout, allow_redirects=True)
            if r.status_code in _TRANSIENT:
                raise requests.exceptions.RequestException(f"HTTP {r.status_code}")
            if r.status_code >= 400:
                return None, "not_found"
            text = r.text.strip()
            return (text, "ok") if text.startswith("@") else (None, "not_found")
        except requests.exceptions.RequestException:
            if attempt < max_retries:
                time.sleep(2 ** attempt)
    return None, "error"


def fetch_bibtex(doi: str, email: str = "", timeout: int = 20,
                 max_retries: int = 3) -> str | None:
    """Backward-compatible wrapper: BibTeX string or None."""
    return fetch_bibtex_ex(doi, email, timeout, max_retries)[0]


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
