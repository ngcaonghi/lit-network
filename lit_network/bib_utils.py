"""
bib_utils.py — BibTeX parsing helpers.

Consolidates the normalize / extract / split / load logic that was duplicated
three times across the original Colab notebook.
"""

import re
from pathlib import Path


# ── Normalization ─────────────────────────────────────────────────────────────

def normalize(doi: str) -> str:
    """Lowercase and strip whitespace, quotes, and doi.org URL prefixes."""
    doi = doi.strip().strip('"').strip("'")
    doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", doi, flags=re.IGNORECASE)
    return doi.strip().lower()


# ── Low-level brace-balanced parser ──────────────────────────────────────────

def extract_braced_value(text: str, start_idx: int) -> tuple[str, int]:
    """
    Given the index of an opening '{', return (inner_text, end_idx)
    respecting nested braces.
    """
    depth, chars = 0, []
    for i in range(start_idx, len(text)):
        ch = text[i]
        if ch == "{":
            if depth > 0:
                chars.append(ch)
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return "".join(chars), i
            chars.append(ch)
        else:
            chars.append(ch)
    return "".join(chars), len(text) - 1


def extract_field(entry: str, field: str) -> str | None:
    """
    Extract the value of a BibTeX field (braced or quoted) from one entry string.
    Returns None if the field is absent.
    """
    # Match: start-of-string | comma | open-brace | whitespace
    # then the field name and '='
    pattern = re.compile(rf"(?:^|[,{{\s]){field}\s*=\s*", re.IGNORECASE)
    m = pattern.search(entry)
    if not m:
        return None
    pos = m.end()
    if pos >= len(entry):
        return None
    if entry[pos] == "{":
        val, _ = extract_braced_value(entry, pos)
        return val.strip()
    elif entry[pos] == '"':
        end_q = entry.find('"', pos + 1)
        return entry[pos + 1 : end_q].strip() if end_q != -1 else None
    return None


def split_entries(bib_text: str) -> list[str]:
    """
    Split raw .bib text into individual @type{...} blocks,
    correctly handling nested braces.
    """
    entries, i, n = [], 0, len(bib_text)
    while i < n:
        at = bib_text.find("@", i)
        if at == -1:
            break
        brace = bib_text.find("{", at)
        if brace == -1:
            break
        _, end_idx = extract_braced_value(bib_text, brace)
        entries.append(bib_text[at : end_idx + 1])
        i = end_idx + 1
    return entries


# ── High-level loaders ────────────────────────────────────────────────────────

def load_dois(path: Path | str) -> list[str]:
    """
    Return a deduplicated list of normalized DOIs from a .bib file.
    Falls back to the 'url' field when no explicit 'doi' field exists.
    Returns [] if the file does not exist.
    """
    path = Path(path)
    if not path.exists():
        return []
    bib_text = path.read_text(encoding="utf-8")
    seen, dois = set(), []
    for entry in split_entries(bib_text):
        raw = extract_field(entry, "doi")
        if not raw:
            url = extract_field(entry, "url")
            if url and "doi.org/" in url.lower():
                raw = url
        if raw:
            nd = normalize(raw)
            if nd and nd not in seen:
                seen.add(nd)
                dois.append(nd)
    return dois


def load_records(path: Path | str, level: int) -> dict[str, dict]:
    """
    Return {normalized_doi: metadata_dict} from a .bib file.
    Each record carries: doi, level, title, year, journal.
    Returns {} if the file does not exist.

    Level convention:
        1 = core (references.bib)
        2 = level2_out  (cited by core)
        3 = level2_in   (citing core)
    """
    path = Path(path)
    if not path.exists():
        return {}
    bib_text = path.read_text(encoding="utf-8")
    records: dict[str, dict] = {}
    for entry in split_entries(bib_text):
        raw = extract_field(entry, "doi")
        if not raw:
            url = extract_field(entry, "url")
            if url and "doi.org/" in url.lower():
                raw = url
        if not raw:
            continue
        nd = normalize(raw)
        if not nd or nd in records:
            continue
        records[nd] = {
            "doi":     nd,
            "level":   level,
            "title":   (extract_field(entry, "title") or "").replace("{", "").replace("}", ""),
            "year":    extract_field(entry, "year") or "",
            "journal": (
                extract_field(entry, "journal") or
                extract_field(entry, "booktitle") or ""
            ),
        }
    return records


# ── BibTeX injection ──────────────────────────────────────────────────────────

def inject_field(bibtex: str, field: str, value: str) -> str:
    """
    Add `field = {value}` to a BibTeX entry if the field is not already present.
    Uses a lambda replacement to avoid regex backreference bugs from abstract text.
    """
    if re.search(rf"^\s*{field}\s*=", bibtex, flags=re.IGNORECASE | re.MULTILINE):
        return bibtex
    value = re.sub(r"\s+", " ", value.replace("{", "").replace("}", "")).strip()
    insertion = f"  {field} = {{{value}}},\n"
    result = re.sub(r"\}\s*$", lambda _: f"\n{insertion}}}", bibtex)
    if result == bibtex:
        print(f"    ⚠ inject_field: could not locate closing brace for '{field}'")
    return result


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def latest_entry_date(path: Path | str):
    """
    Date of the most recent paper in a .bib file, as a datetime.date, or None.

    Uses year + month (+ day if present). A missing month counts as January and
    a missing day as the 1st, so the result errs on the early side and a window
    computed from it is never too short.
    """
    from datetime import date
    path = Path(path)
    if not path.exists():
        return None
    best = None
    for entry in split_entries(path.read_text(encoding="utf-8")):
        y = (extract_field(entry, "year") or "").strip()
        if not (y.isdigit() and 1900 < int(y) <= date.today().year):
            continue
        m_raw = (extract_field(entry, "month") or "").strip().strip("{}").lower()
        if not m_raw:   # CrossRef BibTeX writes bare values: month=may,
            mm = re.search(r"\bmonth\s*=\s*\{?\s*([A-Za-z0-9]+)", entry, re.I)
            m_raw = mm.group(1).lower() if mm else ""
        m = int(m_raw) if m_raw.isdigit() else _MONTHS.get(m_raw[:3], 1)
        d_raw = (extract_field(entry, "day") or "").strip()
        d = int(d_raw) if d_raw.isdigit() else 1
        try:
            cand = date(int(y), min(max(m, 1), 12), min(max(d, 1), 28 if d > 28 else d))
        except ValueError:
            cand = date(int(y), 1, 1)
        if cand <= date.today() and (best is None or cand > best):
            best = cand
    return best


def default_lookback_days(path: Path | str, fallback: int = 8) -> tuple[int, str | None]:
    """(days between the newest core paper and today, that paper's date) — min 1."""
    from datetime import date
    latest = latest_entry_date(path)
    if latest is None:
        return fallback, None
    return max((date.today() - latest).days, 1), latest.isoformat()


# ── Duplicate handling ────────────────────────────────────────────────────────

def canon_doi(doi: str) -> str:
    """
    Canonical form of a DOI for comparisons: no URL / 'doi:' prefix, URL-escapes
    decoded, lower-cased, trailing punctuation and whitespace removed.
    '', None → ''.
    """
    from urllib.parse import unquote
    if not doi:
        return ""
    d = normalize(str(doi))
    d = re.sub(r"^doi:\s*", "", d, flags=re.IGNORECASE)
    if "%" in d:
        d = unquote(d)
    return d.strip().rstrip(".,;").strip().lower()


def dedupe_bib_file(path: Path | str, dry_run: bool = False) -> dict:
    """
    Remove entries that repeat a DOI already present earlier in the same .bib file.
    Of each group the most complete entry (longest text) is kept, in the position of
    the first occurrence. Entries without a DOI are never touched.

    A backup is written next to the file (<name>.bib.bak) before any change.
    Returns {"entries": n, "removed": [dois...], "written": bool}.
    """
    import shutil
    path = Path(path)
    out = {"entries": 0, "removed": [], "written": False}
    if not path.exists():
        return out
    text = path.read_text(encoding="utf-8")
    entries = split_entries(text)
    out["entries"] = len(entries)

    def key(entry: str) -> str:
        raw = extract_field(entry, "doi")
        if not raw:
            url = extract_field(entry, "url")
            raw = url if url and "doi.org/" in url.lower() else ""
        return canon_doi(raw)

    keys = [key(e) for e in entries]
    best: dict[str, int] = {}
    for i, (k, e) in enumerate(zip(keys, entries)):
        if k and (k not in best or len(e) > len(entries[best[k]])):
            best[k] = i
    first: dict[str, int] = {}
    for i, k in enumerate(keys):
        if k and k not in first:
            first[k] = i

    kept, removed = [], []
    for i, (k, e) in enumerate(zip(keys, entries)):
        if not k:
            kept.append(e)
        elif i == first[k]:
            kept.append(entries[best[k]])
            if best[k] != i:
                removed.append(k)
        else:
            if i != best[k]:
                removed.append(k)
    # `removed` lists one DOI per dropped entry
    out["removed"] = removed
    if removed and not dry_run:
        shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
        path.write_text("\n\n".join(e.strip() for e in kept) + "\n", encoding="utf-8")
        out["written"] = True
    return out
