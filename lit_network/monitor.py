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

from .openalex import get_work_id, get_citing_papers, format_paper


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
) -> list[dict]:
    """
    For each core DOI, query OpenAlex for papers published in the last
    `days_lookback` days that cite it.

    Returns only papers NOT already recorded in `state`.
    Updates `state` in-place with the newly seen UIDs.

    Each returned dict has keys: cited_doi, title, authors, date, venue,
    doi, oa_id, uid, url.
    """
    since = (date.today() - timedelta(days=days_lookback)).isoformat()
    all_new: list[dict] = []

    for i, doi in enumerate(core_dois, 1):
        print(f"[{i:>3}/{len(core_dois)}] {doi}", end="  ")

        oa_id = get_work_id(doi, email=email)
        if not oa_id:
            print("⚠ not found in OpenAlex")
            time.sleep(delay)
            continue

        citing = get_citing_papers(oa_id, since_date=since, email=email, delay=delay)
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
) -> list[dict]:
    """
    Fetch ALL papers ever recorded as citing each core DOI in OpenAlex
    (no date filter). Used for the initial Level-2-In build.

    Updates `state` in-place so that future `check_new_citations` calls
    treat everything found here as already seen.

    Returns deduplicated list of formatted paper dicts. Papers with the same
    UID that appear as citing multiple core papers are returned once, with
    `cited_doi` set to the first core paper they were found under.
    """
    all_found: list[dict] = []
    seen_uids: set[str]   = set()   # deduplication across core papers

    for i, doi in enumerate(core_dois, 1):
        print(f"[{i:>3}/{len(core_dois)}] {doi}", end="  ")

        oa_id = get_work_id(doi, email=email)
        if not oa_id:
            print("⚠ not found in OpenAlex")
            time.sleep(delay)
            continue

        citing = get_citing_papers(oa_id, since_date=None, email=email, delay=delay)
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
