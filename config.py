"""
config.py — user-editable settings for the citation network tool.
Edit this file before running main.py.
"""
from pathlib import Path

# ── API credentials ───────────────────────────────────────────────────────────
# Fill in your email to access the CrossRef and OpenAlex "polite pools"
# (faster, higher-priority responses). Strongly recommended.
CROSSREF_EMAIL = ""   # e.g. "yourname@example.com"
OPENALEX_EMAIL = ""   # usually the same address

# ── File paths ────────────────────────────────────────────────────────────────
DATA_DIR        = Path("data")
CORE_BIB        = DATA_DIR / "references.bib"        # Level 1: your curated core set
LEVEL2_OUT_BIB  = DATA_DIR / "level2_out.bib"        # Papers *cited by* core (outgoing)
LEVEL2_IN_BIB   = DATA_DIR / "level2_in.bib"         # Papers *citing* core (incoming)
GRAPH_FILE      = DATA_DIR / "citation_network.graphml"
METRICS_CSV     = DATA_DIR / "graph_metrics.csv"
STATE_FILE      = DATA_DIR / "seen_citations.json"    # tracks already-seen citation IDs
REPORT_FILE     = DATA_DIR / "new_citations.md"
SERVER_STATE    = DATA_DIR / "server_state.json"   # UI: last_update timestamp

# ── Request settings ──────────────────────────────────────────────────────────
REQUEST_DELAY   = 0.5   # seconds between API calls (CrossRef / OpenAlex)
MAX_RETRIES     = 3
TIMEOUT         = 20

# ── Monitor settings ──────────────────────────────────────────────────────────
# Safety overlap in case of indexing delays in OpenAlex
DAYS_LOOKBACK   = 8

# ── Email alerts (all optional; leave blank to skip) ─────────────────────────
SMTP_HOST       = "smtp.gmail.com"
SMTP_PORT       = 587
EMAIL_FROM      = ""       # e.g. "you@gmail.com"
EMAIL_PASSWORD  = ""       # use an app password, NOT your real password
EMAIL_TO        = ""       # where alerts are sent
