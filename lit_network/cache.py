"""
cache.py — Persistent CrossRef cache and a resume/failure ledger.

MessageCache  stores, per DOI, the reference-DOI list and abstract from CrossRef,
              so each DOI is fetched from the network at most once. Only
              definitive answers are cached ("ok" and "not found"); transient
              network errors are never cached, so they are retried next run.

BuildState    small JSON file recording which steps/items completed and which
              calls failed, so a re-run only redoes what is missing.
"""

import json
import os
import threading
from pathlib import Path

from . import crossref
from .bib_utils import normalize


def _atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj), encoding="utf-8")
    os.replace(tmp, path)


class MessageCache:
    """{doi: {"s": "ok"|"nf", "refs": [...], "abstract": "..."}}; path=None → in-memory."""

    def __init__(self, path: Path | None, autoflush: int = 25):
        self.path = Path(path) if path else None
        self._d: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._dirty = 0
        self._autoflush = autoflush
        if self.path and self.path.exists():
            try:
                self._d = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                print(f"⚠  Could not read cache '{self.path}'; starting empty.")

    def get(self, doi: str) -> dict | None:
        return self._d.get(doi)

    def put_ok(self, doi: str, msg: dict) -> None:
        refs = []
        for ref in msg.get("reference", []):
            d = ref.get("DOI") or ref.get("doi")
            if d:
                refs.append(normalize(d))
        ab = msg.get("abstract") or ""
        self._put(doi, {"s": "ok", "refs": refs,
                        "abstract": crossref.clean_jats(ab) if ab else ""})

    def put_missing(self, doi: str) -> None:
        self._put(doi, {"s": "nf", "refs": [], "abstract": ""})

    def _put(self, doi: str, rec: dict) -> None:
        with self._lock:
            self._d[doi] = rec
            self._dirty += 1
            if self._dirty >= self._autoflush:
                self._flush_locked()

    def _flush_locked(self) -> None:
        if self.path:
            _atomic_write(self.path, self._d)
        self._dirty = 0

    def flush(self) -> None:
        with self._lock:
            if self._dirty:
                self._flush_locked()

    def __len__(self) -> int:
        return len(self._d)


def get_message(doi: str, cache: MessageCache, email: str = "",
                timeout: int = 20, max_retries: int = 3) -> tuple[dict | None, str]:
    """
    Cached CrossRef lookup. Returns (record, status):
      "ok"         record = {"s","refs","abstract"}
      "not_found"  CrossRef has no such DOI (cached, not retried)
      "error"      transient failure (NOT cached; will be retried next run)
    """
    rec = cache.get(doi)
    if rec is not None:
        return (rec, "ok") if rec["s"] == "ok" else (None, "not_found")
    msg, status = crossref.fetch_message_ex(doi, email, timeout, max_retries)
    if status == "ok":
        cache.put_ok(doi, msg)
        return cache.get(doi), "ok"
    if status == "not_found":
        cache.put_missing(doi)
        return None, "not_found"
    return None, "error"


class BuildState:
    """Resume + failure ledger stored in data/build_state.json."""

    DEFAULT = {
        "openalex_done":   [],   # core DOIs whose all-time citing list was fully fetched
        "bibtex_missing":  [],   # DOIs with no BibTeX anywhere (permanent; skipped)
        "bibtex_error":    [],   # DOIs whose BibTeX fetch failed transiently
        "openalex_failed": [],   # core DOIs whose OpenAlex fetch was incomplete
        "update_failed":   {},   # core DOI → ISO 'since' date of an incomplete update check
        "wire_failed":     [],   # DOIs whose CrossRef reference list could not be fetched
        "skipped_dois":    [],   # citing papers rejected in triage (not offered again)
    }

    def __init__(self, path: Path):
        self.path = Path(path)
        self.d = json.loads(json.dumps(self.DEFAULT))
        if self.path.exists():
            try:
                self.d.update(json.loads(self.path.read_text(encoding="utf-8")))
            except Exception:
                print(f"⚠  Could not read '{self.path}'; starting fresh.")

    def __getitem__(self, k):
        return self.d[k]

    def set_list(self, key: str, values) -> None:
        self.d[key] = sorted(set(values))

    def add(self, key: str, value) -> None:
        if value not in self.d[key]:
            self.d[key].append(value)

    def discard(self, key: str, value) -> None:
        if value in self.d[key]:
            self.d[key].remove(value)

    def save(self) -> None:
        _atomic_write(self.path, self.d)
