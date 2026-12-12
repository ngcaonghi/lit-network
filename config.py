"""
config.py — user-editable settings for the citation network tool.
Edit this file before running main.py.
"""
from pathlib import Path
import os

# ── API credentials ───────────────────────────────────────────────────────────
# Fill in your email to access the CrossRef and OpenAlex "polite pools"
# (faster, higher-priority responses). Strongly recommended.
CROSSREF_EMAIL = ""   # e.g. "yourname@example.com"
OPENALEX_EMAIL = ""   # usually the same address
# OpenAlex now needs a (free) API key: without one the daily budget is tiny and the
# paging used for citing papers can be refused with "pagination error"/HTTP 429.
# Create one at https://openalex.org/settings/api, or set the OPENALEX_API_KEY env var.
OPENALEX_API_KEY = os.environ.get("OPENALEX_API_KEY", "")

# ── File paths ────────────────────────────────────────────────────────────────
# All project files live in ONE data folder. The default is ./data, but you can
# point the tool at another literature-review project without editing this file:
#   * environment variable:  LITNET_DATA_DIR=/path/to/project
#   * CLI flag:              python main.py build --data-dir /path/to/project
#                            python server.py --data-dir /path/to/project
#   * web UI:                click the folder name in the top bar
# Code reads these as cfg.CORE_BIB etc. at call time, so switching is safe.
import os

DATA_DIR = CORE_BIB = LEVEL2_OUT_BIB = LEVEL2_IN_BIB = None
GRAPH_FILE = METRICS_CSV = STATE_FILE = REPORT_FILE = None
SERVER_STATE = CACHE_FILE = BUILD_STATE = None


def set_data_dir(path) -> Path:
    """(Re)point every project file at `path`. Returns the resolved folder."""
    global DATA_DIR, CORE_BIB, LEVEL2_OUT_BIB, LEVEL2_IN_BIB, GRAPH_FILE, METRICS_CSV
    global STATE_FILE, REPORT_FILE, SERVER_STATE, CACHE_FILE, BUILD_STATE
    DATA_DIR       = Path(path).expanduser()
    CORE_BIB       = DATA_DIR / "references.bib"        # Level 1: your curated core set
    LEVEL2_OUT_BIB = DATA_DIR / "level2_out.bib"        # Papers *cited by* core (outgoing)
    LEVEL2_IN_BIB  = DATA_DIR / "level2_in.bib"         # Papers *citing* core (incoming)
    GRAPH_FILE     = DATA_DIR / "citation_network.graphml"
    METRICS_CSV    = DATA_DIR / "graph_metrics.csv"
    STATE_FILE     = DATA_DIR / "seen_citations.json"   # tracks already-seen citation IDs
    REPORT_FILE    = DATA_DIR / "new_citations.md"
    SERVER_STATE   = DATA_DIR / "server_state.json"     # UI: last_update timestamp
    CACHE_FILE     = DATA_DIR / "crossref_cache.json"   # cached reference lists + abstracts
    BUILD_STATE    = DATA_DIR / "build_state.json"      # resume info + failed-call ledger
    return DATA_DIR


set_data_dir(os.environ.get("LITNET_DATA_DIR") or "data")

# ── Request settings ──────────────────────────────────────────────────────────
REQUEST_DELAY   = 0.5   # seconds between API calls (CrossRef / OpenAlex)
MAX_RETRIES     = 3
TIMEOUT         = 20

# Parallel CrossRef lookups during edge wiring. Only used when CROSSREF_EMAIL is
# set (polite pool allows ~10 req/s and 3 concurrent requests; the anonymous
# public pool allows only 1 concurrent request, so it falls back to 1 worker).
CROSSREF_WORKERS = 3
# Stop a step cleanly after this many consecutive network errors (e.g. you went
# offline) instead of burning through hundreds of doomed requests.
MAX_CONSECUTIVE_ERRORS = 8

# ── Monitor settings ──────────────────────────────────────────────────────────
# Safety overlap in case of indexing delays in OpenAlex
DAYS_LOOKBACK   = 8

# ── Email alerts (all optional; leave blank to skip) ─────────────────────────
SMTP_HOST       = "smtp.gmail.com"
SMTP_PORT       = 587
EMAIL_FROM      = ""       # e.g. "you@gmail.com"
EMAIL_PASSWORD  = ""       # use an app password, NOT your real password
EMAIL_TO        = ""       # where alerts are sent
