# LitNetwork — developer log

Implementation notes, internals and change history. The user-facing guide is `README.md`.

LitNetwork builds, explores and keeps up to date a citation network around a set of **core papers** for a literature review.

Starting from a `references.bib` of core papers, LitNetwork:

- finds the papers your core papers **cite** (*L2-Out*) via CrossRef,
- finds the papers that **cite** your core papers (*L2-In*) via OpenAlex,
- wires everything into a directed citation graph,
- computes graph metrics (PageRank, betweenness, HITS, ...) to help you decide what to read,
- lets you re-run periodically, triage new citing papers, and promote the good ones to core,
- ships a local web UI for visual exploration, in addition to the CLI.

## Layers

| Layer | Name | Meaning | Source | Graph `level` |
|---|---|---|---|---|
| L1 | Core | Your own curated papers | `references.bib` | 1 |
| L2-Out | Cited by core | References of the core papers | CrossRef | 2 |
| L2-In | Cites core | Papers citing the core papers | OpenAlex | 3 |

Edges point from the citing paper to the cited paper.

## Installation

Requires Python 3.10+.

```bash
pip install -r requirements.txt
```

Dependencies: `networkx`, `numpy`, `scipy`, `requests`, `fastapi`, `uvicorn[standard]` (see `requirements.txt`). `main.py` checks for them before doing any network work.

## Setup

1. Put your core papers in `data/references.bib`. Each entry needs a `doi` field.
2. Edit `config.py`:
   - `CROSSREF_EMAIL` and `OPENALEX_EMAIL`: your email, so you are routed to the polite API pools (faster, more reliable).
   - `DAYS_LOOKBACK`: default window for incremental updates.
   - Optional: `SMTP_*` / `EMAIL_*` settings for email notifications.

## Quick start

```bash
python main.py build      # one-off full build (can take a while)
python server.py          # open the web UI at http://localhost:8000
```

## Data files

Everything lives in `data/`:

| File | Content |
|---|---|
| `references.bib` | Core papers (L1). You maintain this; the tool appends promoted papers |
| `level2_out.bib` | Papers cited by core |
| `level2_in.bib` | Papers citing core |
| `citation_network.graphml` | The directed citation graph |
| `graph_metrics.csv` | Per-paper metrics, sorted by PageRank |
| `seen_citations.json` | Which citing papers have already been seen, per core paper |
| `new_citations.md` | Report of the latest update run |
| `server_state.json` | Date of the last update made from the web UI |
| `crossref_cache.json` | Cached CrossRef reference lists and abstracts (so each DOI is fetched once) |
| `build_state.json` | Resume info and ledger of failed calls |

## Command line

```bash
python main.py build                       # full build: L2-Out, L2-In, graph, metrics
python main.py update                      # check for new citing papers, review interactively
python main.py update --days 30            # custom lookback window (default: days since the newest core paper)
python main.py update --no-review          # add all new papers to L2-In automatically
python main.py update --no-rebuild         # skip graph rebuild afterwards
python main.py graph                       # rebuild graph from existing .bib files
python main.py metrics --top 15            # print top papers per metric
python main.py status                      # what's built, what's pending or failed
```

### Resuming, skipping steps, and retrying failures

`build` has four steps: 1 = L2-Out, 2 = L2-In, 3 = wire graph, 4 = metrics.

```bash
python main.py build --steps 3-4           # run only some steps (also: 4, 2, 1,3 ...)
python main.py build                       # after any crash / lost connection: just re-run
python main.py build --retry-missing       # also retry BibTeX that was permanently unavailable
python main.py build --refresh-citing      # re-query OpenAlex for ALL core papers
```

Everything is resumable. Reference lists are cached, OpenAlex results are tracked
per core paper, and network failures are recorded and retried on the next run;
a run that hits several network errors in a row stops cleanly instead of
failing every remaining request. A missing package (e.g. numpy) is detected
before any network work starts. `update` also remembers core papers it failed
to check and re-checks them with a longer window next time.

Adding a paper to `references.bib` and re-running `python main.py build` only
fetches what is new for that paper.

Typical periodic workflow: run `update` every few weeks, decide for each new paper whether to add it to core, keep it as L2-In, or skip it, and let the tool extend the graph and recompute metrics.

## Web UI

```bash
python server.py                           # http://127.0.0.1:8000, opens a browser tab
python server.py --port 8080
python server.py --host 0.0.0.0 --no-browser
```

The graph must exist first (`python main.py build`). The UI has three panes.

**Left: controls**

- Search by title, author, year or DOI
- Layer toggles (Core / L2-Out / L2-In). The view **starts with core papers only**; switching on a layer loads its top papers by PageRank
- *Expand Network*: add N more papers from a layer (highest PageRank first); double-click any paper to load its neighbours
- Node size by any metric; node color by layer, year gradient, or any metric
- Year-range slider and minimum-degree threshold
- Layouts (any can be re-applied at any time): Force, Timeline (year on x, one band per layer), and similarity maps **Isomap / MDS / Spectral** that place papers by shared references and citing papers (works even when papers aren't linked on screen); node-size slider; fit-to-screen
- Check New Citations, Full Rebuild, and exports (BibTeX, metrics CSV, GraphML)

**Center: graph**

- Cytoscape.js canvas with pan, zoom and drag; designed for 500 to 2,000+ nodes
- All nodes are small circles; the ring colour encodes the layer (gold = core, blue = L2-Out, green = L2-In); fill colour and size follow the chosen metric (rank-scaled, so the full range is used)
- Labels (`Author (Year)`) for the top share of papers by PageRank (selectable); labelling every paper when zoomed in is an opt-in checkbox
- Hover to fade everything except a node's neighbors; click to pin that focus
  (outgoing edges orange, incoming edges green)
- Legend updates with the current color encoding

**Core list (next to the graph)**: core papers ranked by the current colour variable (reverse order with the button, hide with *Core list* in the top bar); click a row to jump to the paper.

**Right: inspector and triage**

- *Paper Inspector*: title, authors, year, journal, DOI link, abstract, metrics table, connected papers, **Copy BibTeX**, **Promote to Core**
- *Update Triage*: after "Check New Citations", each new paper can be sent to **Core**, kept in **L2-In**, or skipped; **Apply Triage** writes the decisions, fetches missing BibTeX and L2-Out references, and rebuilds the graph and metrics

Long operations stream live progress into an overlay on the canvas. Only one operation can run at a time.

### API

The UI is a thin client over a JSON API, so you can script against it too.

| Endpoint | Purpose |
|---|---|
| `GET /api/graph?layers=1&top=0` | Cytoscape elements for the chosen layers (default: core only), stats, global metric ranges |
| `POST /api/expand` | Load more papers: a slice of a layer, or one paper's neighbours |
| `GET /api/bibtex/{doi}` | BibTeX entry for a paper |
| `GET /api/abstract/{doi}` | Abstract (from `.bib`, else CrossRef) |
| `POST /api/update` | Check OpenAlex for new citing papers (`{"days": N}`; default = days since the newest core paper) |
| `GET /api/update_default` | `{days, newest_core}`: the default look-back window shown in the UI |
| `GET /api/lookup?doi=` | CrossRef metadata for one DOI (title, authors, year, journal, abstract, reference count) and whether it is already in the graph; writes nothing |
| `POST /api/promote_batch` | Promote a list of DOIs (the cart) with a single rebuild |
| `GET/POST /api/project`, `GET /api/fs`, `POST /api/build` | Project folders: current/recent, switch or create, folder browser, full build (localhost only) |
| `POST /api/triage` | Apply triage decisions |
| `POST /api/promote` | Promote one paper to core |
| `POST /api/rebuild` | Full graph and metrics rebuild |
| `GET /api/tasks/{id}` | Task status and result |
| `GET /api/tasks/{id}/stream` | Server-sent events with live progress |
| `GET /api/export/{bib,csv,graphml}` | Downloads (`bib` accepts `?layer=l1\|l2out\|l2in\|all`) |

Long-running endpoints return a `task_id`; follow it via the stream endpoint.

## Graph metrics

Computed by `lit_network/metrics.py` and saved to `graph_metrics.csv`.

| Metric | What it tells you |
|---|---|
| `in_degree` | Citations within your set: foundational papers |
| `out_degree` | References within your set: reviews, broad methods papers |
| `pagerank` | Prestige-weighted influence; the best single ranking signal |
| `authority_score` | HITS: key contributions cited by many hubs |
| `hub_score` | HITS: surveys and papers that cite many authorities |
| `betweenness` | Bridges between sub-communities |
| `closeness` | How central a paper is in terms of path length |
| `k_core` | Membership in densely interconnected cores |

## Project layout

```
lit-network/
├── main.py               CLI driver (build / update / graph / metrics)
├── server.py             FastAPI web server and API
├── config.py             Paths, emails, request settings
├── requirements.txt
├── static/
│   └── index.html        Single-page web UI (Cytoscape.js)
├── lit_network/
│   ├── bib_utils.py      BibTeX parsing and DOI normalization
│   ├── crossref.py       CrossRef: BibTeX, abstracts, reference lists
│   ├── openalex.py       OpenAlex: citing papers
│   ├── monitor.py        Incremental new-citation detection and state
│   ├── graph_builder.py  Graph construction and edge wiring
│   └── metrics.py        Graph measures
└── data/                 Your .bib files, graph, metrics, state
```

## Notes and limitations

- **Network access**: CrossRef and OpenAlex requests are rate-limited by `REQUEST_DELAY`. A full build or rebuild over thousands of papers can take a long time; later updates are incremental.
- **Missing metadata**: CrossRef occasionally lacks BibTeX or reference lists for a DOI. When BibTeX is missing, a minimal entry is generated from OpenAlex metadata.
- **CDN dependencies**: the web UI loads Cytoscape.js and the fCoSE layout from public CDNs, so the browser needs internet access.
- **Large graphs**: the server parses the graph once and keeps it in memory (re-parsed only when the files change), so only the first request after startup or a rebuild is slow. The browser only ever receives the papers you've loaded.
- **Local use**: the server has no authentication. Keep it on `127.0.0.1` unless you know what you are doing.
- **Back up `data/`**: promotion and triage append to your `.bib` files.

## Working with several projects (data folders)

Everything the tool reads and writes (`references.bib`, `level2_*.bib`, the graph, metrics, caches, state) lives in one **project folder**. The default is `./data`; point anywhere else to run a separate literature review.

**CLI**

```bash
python main.py build  --data-dir ~/reviews/laminar-fmri
python main.py update --data-dir ~/reviews/laminar-fmri
python main.py status --data-dir ~/reviews/laminar-fmri
python server.py --data-dir ~/reviews/laminar-fmri
```

`--data-dir` works on `build`, `update`, `graph`, `metrics`, `status` and `server.py`. You can also set the `LITNET_DATA_DIR` environment variable. The folder must contain `references.bib`.

**Web UI**: the `📁 <folder>` button in the top bar opens a folder browser (project folders are tagged), a path box and recent projects. Typing a path that doesn't exist offers to create it. If a folder has no graph yet, the empty-state screen has a **Run full build** button. Notes:

- Switching is refused while a build/update task is running.
- Recent projects are stored in `projects.json` in the repo root; the server always starts on `--data-dir` / `LITNET_DATA_DIR` / `./data`.
- The shopping cart is kept separately per project.
- The folder browser and project endpoints only accept requests from localhost.

## Graph labels and ego mode

- **Labels** (left panel): choose what share of papers (by PageRank) is always labelled (None/3/5/8/15/25 %), and tick *Label every paper when zoomed in* only if you want the extra labels on zoom. Unticked, labels look the same at every zoom level.
- **Ego mode** exits when you click empty space in the graph (or press Esc).


## Implementation notes added with later features

**Update window default.** `bib_utils.latest_entry_date()` reads `year`/`month`/`day` from `references.bib` (bare values such as `month=may` included; a missing month counts as January, a missing day as the 1st, so the window errs long). `default_lookback_days()` returns days between that date and today (min 1). Used by `main.py update`, `POST /api/update` (when `days` is omitted) and the UI input via `GET /api/update_default`. A long window is harmless: papers already in `seen_citations.json` are skipped. A manual `--days` / UI value always wins.

**Resizable columns.** Three fixed-position splitter elements (`.splitter`) are placed at the panel edges by `placeSplitters()`; dragging sets the CSS variables `--panel-w`, `--list-w`, `--right-w`. Limits (px): left 200–420, core list 200–460, inspector 260–640; the graph keeps at least 380 px. Widths persist in `localStorage` (`litnet_col--*-w`); double-click a splitter to reset. `cy.resize()` runs after every change.

**Add by DOI.** `GET /api/lookup` normalises the DOI (URL / `doi:` prefixes stripped, format checked), fetches the CrossRef message with 2 attempts and returns metadata. Statuses: 400 bad format, 404 unknown to CrossRef, 502 network. If the DOI is already in the graph, the UI loads it with `POST /api/expand {mode:"nodes", dois:[…]}` and inspects it as a normal node. Otherwise the result is shown by `inspectExternal()` as "Not in graph" and can be added to the cart (stored with its metadata, `level: 0`, so it survives reloads). Promotion reuses `_promote_many`, which fetches BibTeX itself when the DOI is in none of the `.bib` files. Nothing is written until the cart is promoted.

**Projects.** `config.set_data_dir()` reassigns all path globals; code reads them as `cfg.NAME` at call time. See `server.py` "Projects" for the endpoints; `projects.json` holds recents.

**De-duplication of update results.** `monitor.check_new_citations` returns one hit per (core paper, citing paper), so a paper citing several core papers used to appear several times and be written to `level2_in.bib` several times. `monitor.dedupe_papers()` now runs after the check (in `main.py update` and `POST /api/update`): it merges hits by canonical DOI (`bib_utils.canon_doi`: URL/`doi:` prefix, escapes, case, trailing dot), falls back to the OpenAlex id when there is no DOI, keeps all citing-targets in `cited_dois`, and drops DOIs already in core / L2-In (`references.bib`, `level2_in.bib`) or in `build_state.json["skipped_dois"]`. Papers already in L2-Out are deliberately kept (they would become L3 nodes). Triage: `POST /api/triage` collapses repeated DOIs (core beats l2in beats skip), no longer appends the same core DOI twice, and records skipped DOIs in `skipped_dois`; the UI now sends skip decisions too, and the CLI review records rejections. `python main.py dedupe [--dry-run]` calls `bib_utils.dedupe_bib_file()` on the three `.bib` files: within-file repeats only (the most complete entry is kept, `.bak` backup written, entries without a DOI untouched). Cross-layer repeats are intentional (a core paper is also an L2-In paper; the graph gives core priority).

**OpenAlex key and quota.** OpenAlex requires an API key (free: $1/day budget, resets midnight UTC; much smaller without one) and a missing key can break cursor paging. `openalex.API_KEY` comes from `config.OPENALEX_API_KEY` / env `OPENALEX_API_KEY` and is sent as `Authorization: Bearer` (never in the URL). `_retry_get` classifies responses: 401/403 → "key rejected / missing"; 429 whose body mentions credits/budget/quota → "daily budget used up"; other 429 → backoff honouring `Retry-After`, then a pause if it persists. For the first two it sets a 10-minute block (`openalex.blocked()`), so remaining calls return "error" instantly without hitting the network; `check_new_citations` and `fetch_all_citing` stop the loop and put all unprocessed core DOIs in the existing failed ledger, so the next run retries just those. The server calls `openalex.reset_block()` at the start of every task. `python main.py status` shows whether a key is set.

## Known limitations

- Duplicates that have *different* DOIs (a preprint and its journal version) are not merged; only identical DOIs are.

- In `update`, a BibTeX network error still writes a minimal OpenAlex stub that is not upgraded later.
- Timeline layout has no year-axis labels.
- Isomap/MDS/Spectral layouts are recomputed on each expansion, so papers can move.
- A core-only view can look scattered when core papers share few direct links.
- Papers added by DOI whose CrossRef record has no BibTeX at doi.org cannot be promoted (they stay in the cart and are reported as failed).
- Sandbox tests ran against faked CrossRef/OpenAlex responses; real network behaviour was not exercised there.
