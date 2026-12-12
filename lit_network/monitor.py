"""
monitor.py — Citation state management and new-citation detection via OpenAlex.

The state file (seen_citations.json) records which citing-paper UIDs (DOI or
OpenAlex ID) have already been seen for each core DOI, so only genuinely new
papers are surfaced on each update run.
"""

import json
import smtplib
import time
from datetime import date, timedelta
from email.mime.text import MIMEText
from pathlib import Path

from . import openalex
from .openalex import get_work_id_ex, get_citing_papers_ex, format_paper


# ── State persistence ─────────────────────────────────────────────────────────

def load_state(path: Path) -> dict[str, set]:
    """
    Load {core_doi: set_of_seen_citing_uids} from the JSON state file.
    Returns {} if the file does not exist yet.
    """
    if path.exists():
        raw = json.loads(path.read_text(encoding="utf-8"))
        return {k: set(v) for k, v in raw.items()}
    return {}


def save_state(path: Path, state: dict[str, set]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({k: list(v) for k, v in state.items()}, indent=2),
        encoding="utf-8",
    )


# ── Citation fetching ─────────────────────────────────────────────────────────

def check_new_citations(
    core_dois: list[str],
    state: dict[str, set],
    email: str = "",
    days_lookback: int = 8,
    delay: float = 0.5,
    failed: dict | None = None,
) -> list[dict]:
    """
    For each core DOI, query OpenAlex for papers published in the last
    `days_lookback` days that cite it.

    Returns only papers NOT already recorded in `state`.
    Updates `state` in-place with the newly seen UIDs.

    If `failed` is given, core DOIs whose lookup hit a network error (or only
    partially completed) are recorded in it as {core_doi: since_date}, so the
    caller can retry them later with a long enough window.

    Each returned dict has keys: cited_doi, title, authors, date, venue,
    doi, oa_id, uid, url.
    """
    since = (date.today() - timedelta(days=days_lookback)).isoformat()
    all_new: list[dict] = []

    for i, doi in enumerate(core_dois, 1):
        if openalex.blocked():          # quota used up / key rejected: stop, retry later
            rest = core_dois[i - 1:]
            if failed is not None:
                failed.update({d: since for d in rest})
            print(f"\n⏸  OpenAlex unavailable, {len(rest)} core paper(s) left for the next run: "
                  f"{openalex.blocked()}")
            break
        print(f"[{i:>3}/{len(core_dois)}] {doi}", end="  ")

        oa_id, st = get_work_id_ex(doi, email=email)
        if not oa_id:
            if st == "error":
                print("⚠ network error — will retry later")
                if failed is not None:
                    failed[doi] = since
            else:
                print("⚠ not found in OpenAlex")
            time.sleep(delay)
            continue

        citing, complete = get_citing_papers_ex(oa_id, since_date=since,
                                                email=email, delay=delay)
        if not complete and failed is not None:
            failed[doi] = since
        seen   = state.get(doi, set())

        new = []
        for p in citing:
            fp  = format_paper(p)
            uid = fp["uid"]
            if uid and uid not in seen:
                new.append(fp)
                seen.add(uid)

        state[doi] = seen
        if new:
            print(f"🆕 {len(new)} new")
            for fp in new:
                all_new.append({"cited_doi": doi, **fp})
        else:
            print("✓ nothing new")

        time.sleep(delay)

    return all_new


def fetch_all_citing(
    core_dois: list[str],
    state: dict[str, set],
    email: str = "",
    delay: float = 0.5,
    skip: set | None = None,
    failed: list | None = None,
) -> list[dict]:
    """
    Fetch ALL papers ever recorded as citing each core DOI in OpenAlex
    (no date filter). Used for the initial Level-2-In build.

    Updates `state` in-place so that future `check_new_citations` calls
    treat everything found here as already seen.

    `skip`   : core DOIs already fully fetched on an earlier run (not re-queried).
    `failed` : if given, core DOIs with a network error / incomplete result are
               appended, so the caller can leave them un-"done" and retry.

    Returns deduplicated list of formatted paper dicts. Papers with the same
    UID that appear as citing multiple core papers are returned once, with
    `cited_doi` set to the first core paper they were found under.
    """
    all_found: list[dict] = []
    seen_uids: set[str]   = set()   # deduplication across core papers

    for i, doi in enumerate(core_dois, 1):
        if openalex.blocked():          # quota used up / key rejected: stop, retry later
            rest = [d for d in core_dois[i - 1:] if not (skip and d in skip)]
            if failed is not None:
                failed.extend(rest)
            print(f"\n⏸  OpenAlex unavailable, {len(rest)} core paper(s) left for the next run: "
                  f"{openalex.blocked()}")
            break
        print(f"[{i:>3}/{len(core_dois)}] {doi}", end="  ")

        if skip and doi in skip:
            print("✓ already fetched (skipped)")
            continue

        oa_id, st = get_work_id_ex(doi, email=email)
        if not oa_id:
            if st == "error":
                print("⚠ network error — will retry on next run")
                if failed is not None:
                    failed.append(doi)
            else:
                print("⚠ not found in OpenAlex")
            time.sleep(delay)
            continue

        citing, complete = get_citing_papers_ex(oa_id, since_date=None,
                                                email=email, delay=delay)
        if not complete and failed is not None:
            failed.append(doi)
        seen   = state.get(doi, set())

        added = 0
        for p in citing:
            fp  = format_paper(p)
            uid = fp["uid"]
            if not uid:
                continue
            seen.add(uid)
            if uid not in seen_uids:
                seen_uids.add(uid)
                all_found.append({"cited_doi": doi, **fp})
                added += 1

        state[doi] = seen
        print(f"✓ {len(citing)} citing papers ({added} unique across all core DOIs)")
        time.sleep(delay)

    return all_found


# ── Reporting ─────────────────────────────────────────────────────────────────

def write_report(new_papers: list[dict], path: Path) -> None:
    """Write a Markdown report of new citing papers."""
    today = date.today()
    lines = [
        f"# New Citations — {today}\n",
        f"{len(new_papers)} new paper(s) found citing your core set.\n",
    ]
    for p in new_papers:
        lines += [
            f"## {p['title']}",
            f"**Authors:** {p['authors']}",
            f"**Venue:** {p['venue']}  |  **Date:** {p['date']}",
            f"**Cites your paper:** `{p['cited_doi']}`",
            f"**DOI/URL:** {p['url']}\n",
        ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n📄 Report saved → '{path}'")


def send_email(subject: str, body: str, cfg) -> None:
    """Send an email alert if SMTP config is provided."""
    if not all([cfg.EMAIL_FROM, cfg.EMAIL_PASSWORD, cfg.EMAIL_TO]):
        return
    msg          = MIMEText(body, "plain")
    msg["Subject"] = subject
    msg["From"]    = cfg.EMAIL_FROM
    msg["To"]      = cfg.EMAIL_TO
    with smtplib.SMTP(cfg.SMTP_HOST, cfg.SMTP_PORT) as s:
        s.starttls()
        s.login(cfg.EMAIL_FROM, cfg.EMAIL_PASSWORD)
        s.sendmail(cfg.EMAIL_FROM, cfg.EMAIL_TO, msg.as_string())
    print("  📧 Email sent.")


# ── De-duplication ────────────────────────────────────────────────────────────

def dedupe_papers(
    papers: list[dict],
    known: set[str] | None = None,
    skipped: set[str] | None = None,
) -> tuple[list[dict], dict]:
    """
    Collapse a list of "new citing paper" dicts to one entry per DOI.

    • The same paper is found once per core paper it cites; those hits are merged
      and every core paper it cites is kept in `cited_dois` (`cited_doi` stays the
      first one, for compatibility).
    • Papers whose DOI is in `known` (already in core / L2-In) or in `skipped`
      (rejected in an earlier triage) are dropped.
    • Papers without a DOI are merged on their OpenAlex id instead.
    • DOIs are compared in canonical form (case, URL prefix, escapes, trailing dot).

    Returns (unique_papers, stats) with stats = {"merged", "known", "skipped"}.
    """
    from .bib_utils import canon_doi
    known   = {canon_doi(d) for d in (known or set())}
    skipped = {canon_doi(d) for d in (skipped or set())}
    out: dict[str, dict] = {}
    stats = {"merged": 0, "known": 0, "skipped": 0}

    for p in papers:
        doi = canon_doi(p.get("doi", ""))
        key = doi or p.get("oa_id") or p.get("uid") or ""
        if not key:
            continue
        if doi and doi in known:
            stats["known"] += 1
            continue
        if doi and doi in skipped:
            stats["skipped"] += 1
            continue
        cited = p.get("cited_doi", "")
        if key in out:
            stats["merged"] += 1
            have = out[key]
            if cited and cited not in have["cited_dois"]:
                have["cited_dois"].append(cited)
            for f in ("title", "authors", "date", "venue"):      # fill gaps from the duplicate
                if not have.get(f) or have.get(f) in ("No title", "unknown venue"):
                    have[f] = p.get(f, have.get(f))
            continue
        q = dict(p)
        q["doi"] = doi
        q["cited_dois"] = [cited] if cited else []
        out[key] = q
    return list(out.values()), stats


def describe_dedupe(stats: dict) -> str:
    parts = []
    if stats["merged"]:
        parts.append(f"{stats['merged']} duplicate hit(s) merged")
    if stats["known"]:
        parts.append(f"{stats['known']} already in your core / L2-In lists")
    if stats["skipped"]:
        parts.append(f"{stats['skipped']} skipped in an earlier review")
    return ("De-duplicated: " + "; ".join(parts) + ".") if parts else ""
