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
