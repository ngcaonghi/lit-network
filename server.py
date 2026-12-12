"""
server.py — Local web server and API for the LitNetwork UI.

Usage:
    python server.py                        # http://localhost:8000
    python server.py --port 8080
    python server.py --host 0.0.0.0 --no-browser
"""

import argparse
import asyncio
import re
import io
import json
import os
import queue as _queue
import threading
import time
import traceback
import uuid
import webbrowser
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

# Always run relative to this file so config paths resolve correctly.
_ORIG_CWD = Path.cwd()          # relative --data-dir paths are relative to where the user ran us
os.chdir(Path(__file__).parent)

import networkx as nx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import config as cfg
from lit_network import bib_utils, crossref, graph_builder, metrics, monitor, openalex
from lit_network.cache import BuildState, MessageCache
from lit_network import projection

if getattr(cfg, "OPENALEX_API_KEY", ""):
    openalex.API_KEY = cfg.OPENALEX_API_KEY


# ── App & state ───────────────────────────────────────────────────────────────

app = FastAPI(title="LitNetwork", docs_url=None, redoc_url=None)

_tasks: dict[str, dict] = {}          # task_id → {status, queue, result, error}
_io_lock = threading.Lock()           # prevents concurrent stdout redirection


# ── Server-state helpers ──────────────────────────────────────────────────────

def _load_srv() -> dict:
    if cfg.SERVER_STATE.exists():
        try:
            return json.loads(cfg.SERVER_STATE.read_text())
        except Exception:
            pass
    return {"last_update": None}


def _save_srv(state: dict) -> None:
    cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
    cfg.SERVER_STATE.write_text(json.dumps(state, indent=2))


# ── Progress capture + task plumbing ─────────────────────────────────────────

class _Cap(io.TextIOBase):
    """Redirect stdout → thread-safe queue; also echoes to original stdout."""
    def __init__(self, q: "_queue.Queue[dict | None]"):
        super().__init__()
        self._q = q
        self._orig = sys_stdout_ref
        self._buf = ""

    def write(self, s: str) -> int:
        if self._orig:
            self._orig.write(s)
            self._orig.flush()
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            stripped = line.rstrip()
            if stripped:
                self._q.put({"type": "log", "text": stripped})
        return len(s)

    def flush(self) -> None:
        if self._orig:
            self._orig.flush()


import sys
sys_stdout_ref = sys.stdout   # captured before any redirects


def _new_task(label: str = "") -> tuple[str, "_queue.Queue"]:
    tid = str(uuid.uuid4())[:8]
    q: _queue.Queue = _queue.Queue()
    _tasks[tid] = {
        "status": "running", "queue": q,
        "label": label, "result": None, "error": None,
        "started": datetime.utcnow().isoformat(),
    }
    return tid, q


def _finish(tid: str, result: Any = None, error: str | None = None) -> None:
    _tasks[tid]["status"] = "done" if error is None else "error"
    _tasks[tid]["result"] = result
    _tasks[tid]["error"] = error
    _tasks[tid]["queue"].put(None)   # sentinel


def _run(tid: str, fn, *args, **kwargs) -> None:
    """Run fn in a background thread, capturing stdout to the task queue."""
    q = _tasks[tid]["queue"]
    if not _io_lock.acquire(timeout=1.0):
        q.put({"type": "log", "text": "⚠  Another operation is already running. Please wait."})
        _finish(tid, error="Another operation running")
        return
    cap = _Cap(q)
    try:
        with redirect_stdout(cap):
            result = fn(*args, **kwargs)
        _finish(tid, result=result)
    except Exception as exc:
        for line in traceback.format_exc().splitlines():
            if line.strip():
                q.put({"type": "log", "text": line})
        _finish(tid, error=str(exc))
    finally:
        _io_lock.release()


def _launch(label: str, fn, *args, **kwargs) -> str:
    openalex.reset_block()          # a new task always gets a fresh chance (e.g. after fixing the key)
    tid, _ = _new_task(label)
    t = threading.Thread(target=_run, args=(tid, fn) + args, kwargs=kwargs, daemon=True)
    t.start()
    return tid


# ── Data loading helpers ──────────────────────────────────────────────────────

def _load_graph() -> nx.DiGraph | None:
    if not cfg.GRAPH_FILE.exists():
        return None
    G = nx.read_graphml(cfg.GRAPH_FILE)
    for n in G.nodes():
        try:
            G.nodes[n]["level"] = int(G.nodes[n].get("level", 1))
        except (ValueError, TypeError):
            G.nodes[n]["level"] = 1
    return G


def _load_extras() -> dict[str, dict]:
    """Return {doi: {abstract, authors}} from all three .bib files."""
    out: dict[str, dict] = {}
    for path in [cfg.CORE_BIB, cfg.LEVEL2_OUT_BIB, cfg.LEVEL2_IN_BIB]:
        if not path.exists():
            continue
        bib_text = path.read_text(encoding="utf-8")
        for entry in bib_utils.split_entries(bib_text):
            raw = bib_utils.extract_field(entry, "doi") or bib_utils.extract_field(entry, "url")
            if not raw:
                continue
            doi = bib_utils.normalize(raw)
            if not doi or doi in out:
                continue
            abstract = bib_utils.extract_field(entry, "abstract") or ""
            author_raw = bib_utils.extract_field(entry, "author") or ""
            authors = ""
            if author_raw:
                parts = [a.strip() for a in author_raw.split(" and ")]
                first = parts[0].split(",")[0].strip() if "," in parts[0] else parts[0].split()[0]
                authors = first + (" et al." if len(parts) > 1 else "")
            out[doi] = {"abstract": abstract, "authors": authors}
    return out


def _load_full_bibtex() -> dict[str, str]:
    """Return {doi: full_bibtex_entry} from all .bib files."""
    out: dict[str, str] = {}
    for path in [cfg.CORE_BIB, cfg.LEVEL2_OUT_BIB, cfg.LEVEL2_IN_BIB]:
        if not path.exists():
            continue
        bib_text = path.read_text(encoding="utf-8")
        for entry in bib_utils.split_entries(bib_text):
            raw = bib_utils.extract_field(entry, "doi") or bib_utils.extract_field(entry, "url")
            if not raw:
                continue
            doi = bib_utils.normalize(raw)
            if doi and doi not in out:
                out[doi] = entry
    return out


def _load_metrics_csv() -> dict[str, dict]:
    if not cfg.METRICS_CSV.exists():
        return {}
    import csv
    out: dict[str, dict] = {}
    with open(cfg.METRICS_CSV, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            doi = row.get("doi", "").strip()
            if doi:
                out[doi] = {
                    k: (float(v) if "." in str(v) and v.replace(".", "").replace("-", "").isdigit()
                        else int(v) if str(v).lstrip("-").isdigit() else v)
                    for k, v in row.items() if k != "doi"
                }
    return out


# ── Graph index (cached in memory; rebuilt only when data files change) ───────

_METRIC_KEYS = ["in_degree", "out_degree", "pagerank", "authority_score",
                "hub_score", "betweenness", "closeness", "k_core"]
_IDX: dict = {"key": None, "data": None}
_IDX_LOCK = threading.Lock()


def _file_key() -> tuple:
    paths = (cfg.GRAPH_FILE, cfg.METRICS_CSV, cfg.CORE_BIB, cfg.LEVEL2_OUT_BIB, cfg.LEVEL2_IN_BIB)
    return tuple(p.stat().st_mtime_ns if p.exists() else 0 for p in paths)


def _graph_index() -> dict | None:
    """
    Parse GraphML + metrics + .bib files ONCE and keep the result in memory.
    Re-parsed only when one of the files changes on disk. This is what makes
    repeated requests fast for 10k+ node graphs.
    """
    key = _file_key()
    with _IDX_LOCK:
        if _IDX["key"] == key and _IDX["data"] is not None:
            return _IDX["data"]
        G = _load_graph()
        if G is None:
            return None
        extras, mets = _load_extras(), _load_metrics_csv()
        nodes: dict[str, dict] = {}
        for doi, d in G.nodes(data=True):
            m, ex = mets.get(doi, {}), extras.get(doi, {})
            row = {"id": doi, "doi": doi, "level": int(d.get("level", 1)),
                   "title": d.get("title", doi), "year": d.get("year", ""),
                   "journal": d.get("journal", ""), "authors": ex.get("authors", "")}
            for k in _METRIC_KEYS:
                row[k] = m.get(k, 0)
            nodes[doi] = row
        edges = [(u, v, dd.get("edge_type", "")) for u, v, dd in G.edges(data=True)]
        out_adj: dict[str, list] = {}
        in_adj: dict[str, list] = {}
        for u, v, _ in edges:
            out_adj.setdefault(u, []).append(v)
            in_adj.setdefault(v, []).append(u)
        by_level: dict[int, list] = {1: [], 2: [], 3: []}
        for doi, row in nodes.items():
            by_level.setdefault(row["level"], []).append(doi)
        for lv in by_level:      # most important first, so "top N" is meaningful
            by_level[lv].sort(key=lambda d: -float(nodes[d]["pagerank"] or 0))
        ranges = {}
        for k in _METRIC_KEYS:
            vals = [float(r[k] or 0) for r in nodes.values()]
            ranges[k] = [min(vals, default=0), max(vals, default=0)]
        yrs = [int(r["year"]) for r in nodes.values() if str(r["year"]).isdigit() and int(r["year"]) > 1900]
        ranges["year"] = [min(yrs, default=2000), max(yrs, default=2025)]
        data = {
            "nodes": nodes, "edges": edges, "out": out_adj, "in": in_adj,
            "etype": {(u, v): t for u, v, t in edges},
            "by_level": by_level, "ranges": ranges,
            "abstracts": {d: e.get("abstract", "") for d, e in extras.items()},
            "bibtex": _load_full_bibtex(),
            "stats": {"total_nodes": len(nodes), "total_edges": len(edges),
                      "l1_core": len(by_level[1]), "l2_out": len(by_level[2]),
                      "l3_in": len(by_level[3])},
        }
        _IDX["key"], _IDX["data"] = key, data
        return data


async def _ix() -> dict | None:
    """Build/fetch the graph index off the event loop (first parse can take seconds)."""
    return await asyncio.get_event_loop().run_in_executor(None, _graph_index)


def _payload(ix: dict, ids: set[str], have: set[str] | None = None) -> dict:
    """Cytoscape elements for `ids`; edges between ids∪have that touch ≥1 of ids."""
    scope = ids | (have or set())
    nodes = [{"data": ix["nodes"][d]} for d in ids if d in ix["nodes"]]
    seen, edges = set(), []
    for d in ids:
        for t in ix["out"].get(d, []):
            if t in scope:
                seen.add((d, t))
        for src in ix["in"].get(d, []):
            if src in scope:
                seen.add((src, d))
    et = ix["etype"]
    for u, v in seen:
        edges.append({"data": {"id": f"{u}__{v}", "source": u, "target": v,
                               "edge_type": et.get((u, v), "")}})
    return {"nodes": nodes, "edges": edges}


@app.get("/api/graph")
async def api_graph(layers: str = "1", top: int = 0):
    """
    Initial load. Default = core papers only (+ edges among them), which is
    small and fast regardless of how large the full graph is.
    `layers` is a comma list (1,2,3); `top` limits each non-core layer to its
    N highest-PageRank papers (0 = all of that layer).
    """
    ix = await _ix()
    if ix is None:
        return JSONResponse(status_code=404, content={
            "error": "No graph found. Run 'python main.py build' first."})
    ids: set[str] = set()
    for lv in sorted({int(x) for x in layers.split(",") if x.strip().isdigit()}):
        pool = ix["by_level"].get(lv, [])
        ids.update(pool if (lv == 1 or top <= 0) else pool[:top])
    el = _payload(ix, ids)
    return {"elements": el, "stats": ix["stats"], "ranges": ix["ranges"],
            "last_update": _load_srv().get("last_update")}


class ExpandReq(BaseModel):
    mode: str                       # "layer" | "neighbors"
    layer: int | None = None        # for mode=layer
    top: int = 200                  # how many more to load (0 = all remaining)
    doi: str | None = None          # for mode=neighbors
    direction: str = "both"         # "out" (cited by doi) | "in" (citing doi) | "both"
    have: list[str] = []            # ids already on screen (not re-sent)
    dois: list[str] = []            # for mode=nodes: specific papers to load


@app.post("/api/expand")
async def api_expand(req: ExpandReq):
    """Add more papers to the current view, either a slice of a layer or one paper's neighbours."""
    ix = await _ix()
    if ix is None:
        raise HTTPException(404, "No graph found.")
    have = set(req.have)
    if req.mode == "layer":
        pool = [d for d in ix["by_level"].get(req.layer or 0, []) if d not in have]
        new = set(pool if req.top <= 0 else pool[:req.top])
        remaining = len(pool) - len(new)
    elif req.mode == "neighbors" and req.doi in ix["nodes"]:
        nb: set[str] = set()
        if req.direction in ("out", "both"):
            nb.update(ix["out"].get(req.doi, []))
        if req.direction in ("in", "both"):
            nb.update(ix["in"].get(req.doi, []))
        new = {d for d in nb if d not in have}
        remaining = 0
    elif req.mode == "nodes":
        new = {d for d in req.dois if d in ix["nodes"] and d not in have}
        remaining = 0
    else:
        raise HTTPException(400, "Bad expand request.")
    el = _payload(ix, new, have)
    return {"elements": el, "added": len(new), "remaining": remaining}


class LayoutReq(BaseModel):
    method: str = "isomap"          # isomap | mds | spectral
    ids: list[str]


@app.post("/api/layout")
async def api_layout(req: LayoutReq):
    """Similarity-based 2-D positions for the given papers (see lit_network/projection.py)."""
    if req.method not in projection.METHODS:
        raise HTTPException(400, f"Unknown method. Choose from {', '.join(projection.METHODS)}.")
    if len(req.ids) > projection.MAX_NODES:
        raise HTTPException(400, f"Too many papers ({len(req.ids)}) for this layout; "
                                 f"limit is {projection.MAX_NODES}. Hide a layer or raise the min-degree filter.")
    ix = await _ix()
    if ix is None:
        raise HTTPException(404, "No graph found.")
    ids = [d for d in req.ids if d in ix["nodes"]]
    loop = asyncio.get_event_loop()
    pos = await loop.run_in_executor(
        None, lambda: projection.project(ids, ix["out"], ix["in"], req.method))
    return {"positions": pos}


# ── Projects (switch the data folder from the UI) ────────────────────────────

_PROJECTS_FILE = Path(__file__).parent / "projects.json"     # recent folders (not inside any project)


def _recent_projects() -> list[str]:
    try:
        return json.loads(_PROJECTS_FILE.read_text()).get("recent", [])
    except Exception:
        return []


def _remember_project(path: Path) -> None:
    rec = [str(path)] + [r for r in _recent_projects() if r != str(path)]
    try:
        _PROJECTS_FILE.write_text(json.dumps({"recent": rec[:8]}, indent=2))
    except OSError:
        pass


def _is_project(p: Path) -> bool:
    return (p / "references.bib").exists() or (p / "citation_network.graphml").exists()


def _project_info() -> dict:
    d = Path(cfg.DATA_DIR).resolve()
    return {"path": str(d), "name": d.name, "has_core": cfg.CORE_BIB.exists(),
            "has_graph": cfg.GRAPH_FILE.exists(),
            "recent": [r for r in _recent_projects() if r != str(d) and Path(r).is_dir()]}


def _switch_project(path: Path) -> None:
    """Point everything at `path` and drop every in-memory cache tied to the old folder."""
    cfg.set_data_dir(path.resolve())
    with _IDX_LOCK:
        _IDX["key"], _IDX["data"] = None, None
    m = sys.modules.get("main")            # CLI helpers keep their own cache/state singletons
    if m is not None:
        m._CACHE, m._STATE = None, None
    _remember_project(path.resolve())


def _require_local(request: Request) -> None:
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise HTTPException(403, "Folder browsing is only available from the machine running the server.")


@app.get("/api/project")
async def api_project():
    return _project_info()


class ProjectReq(BaseModel):
    path: str
    create: bool = False


@app.post("/api/project")
async def api_set_project(req: ProjectReq, request: Request):
    _require_local(request)
    if _io_lock.locked():
        raise HTTPException(409, "An operation is running. Wait for it to finish before switching folders.")
    p = Path(req.path).expanduser()
    if not p.is_absolute():
        p = _ORIG_CWD / p
    if not p.exists():
        if not req.create:
            raise HTTPException(404, f"Folder not found: {p}")
        p.mkdir(parents=True)
    if not p.is_dir():
        raise HTTPException(400, f"Not a folder: {p}")
    _switch_project(p)
    return _project_info()


@app.get("/api/fs")
async def api_fs(request: Request, path: str = ""):
    """List sub-folders so the UI can offer a folder picker (local machine only)."""
    _require_local(request)
    p = Path(path).expanduser() if path else Path(cfg.DATA_DIR).resolve().parent
    if not p.is_absolute():
        p = _ORIG_CWD / p
    p = p.resolve()
    if not p.is_dir():
        raise HTTPException(404, f"Not a folder: {p}")
    dirs = []
    try:
        for c in sorted(p.iterdir(), key=lambda x: x.name.lower()):
            if c.is_dir() and not c.name.startswith("."):
                dirs.append({"name": c.name, "path": str(c), "is_project": _is_project(c)})
    except PermissionError:
        raise HTTPException(403, f"No permission to read {p}")
    return {"path": str(p), "parent": str(p.parent) if p.parent != p else None,
            "is_project": _is_project(p), "dirs": dirs}


@app.post("/api/build")
async def api_build():
    """Run the full CLI build (steps 1-4) on the current project folder, with live progress."""
    def _do():
        import argparse as _ap
        import main as cli
        cli._CACHE, cli._STATE = None, None
        try:
            cli.cmd_build(_ap.Namespace(steps=None, retry_missing=False, refresh_citing=False))
        except SystemExit as e:
            if e.code not in (0, None):
                raise RuntimeError("Build stopped early; see the log above.")
        with _IDX_LOCK:
            _IDX["key"], _IDX["data"] = None, None
    return {"task_id": _launch("Full build", _do)}


# ── BibTeX / abstract endpoints ───────────────────────────────────────────────

@app.get("/api/bibtex/{doi:path}")
async def api_bibtex(doi: str):
    doi = bib_utils.normalize(doi)
    ix = await _ix()
    entry = (ix["bibtex"] if ix else _load_full_bibtex()).get(doi)
    if not entry:
        raise HTTPException(404, f"No BibTeX for {doi}")
    return {"doi": doi, "bibtex": entry}


@app.get("/api/lookup")
async def api_lookup(doi: str):
    """
    Look up ONE paper by DOI (for manually adding papers). Returns what the
    inspector needs; nothing is written to disk. If the paper is already in
    the graph the response says so and gives its layer.
    """
    d = bib_utils.normalize(re.sub(r"^doi:\s*", "", doi.strip(), flags=re.IGNORECASE))
    if not re.match(r"^10\.\d+/\S+$", d):
        raise HTTPException(400, "That doesn't look like a DOI (expected e.g. 10.1016/j.neuroimage.2020.117000).")
    ix = await _ix()
    node = (ix["nodes"].get(d) if ix else None)
    loop = asyncio.get_event_loop()
    msg, status = await loop.run_in_executor(
        None, lambda: crossref.fetch_message_ex(d, cfg.CROSSREF_EMAIL, cfg.TIMEOUT, 2))
    if status == "not_found" and not node:
        raise HTTPException(404, f"CrossRef has no record of {d}.")
    if status == "error" and not node:
        raise HTTPException(502, "Could not reach CrossRef. Check your connection and try again.")
    info = {"doi": d, "id": d, "in_graph": bool(node), "level": node["level"] if node else 0,
            "title": "", "year": "", "journal": "", "authors": "", "authors_full": "",
            "abstract": "", "n_refs": 0}
    if msg:
        title, year, journal = crossref.extract_meta(msg)
        people = [" ".join(x for x in (a.get("given"), a.get("family")) if x) or a.get("name", "")
                  for a in msg.get("author", [])]
        fams = [a.get("family") or a.get("name", "") for a in msg.get("author", [])]
        info.update(title=title, year=year, journal=journal,
                    authors=(fams[0] + (" et al." if len(fams) > 1 else "")) if fams else "",
                    authors_full="; ".join(p for p in people if p),
                    abstract=crossref.clean_jats(msg.get("abstract", "") or ""),
                    n_refs=len(crossref.get_ref_dois(msg)))
    elif node:
        info.update(title=node["title"], year=node["year"], journal=node["journal"],
                    authors=node["authors"])
    return info


@app.get("/api/abstract/{doi:path}")
async def api_abstract(doi: str):
    doi = bib_utils.normalize(doi)
    ix = await _ix()
    ab = (ix["abstracts"] if ix else {}).get(doi, "")
    if ab:
        return {"doi": doi, "abstract": ab}
    # Not stored locally: fetch from CrossRef on demand
    loop = asyncio.get_event_loop()
    msg = await loop.run_in_executor(
        None, lambda: crossref.fetch_message(doi, email=cfg.CROSSREF_EMAIL, timeout=cfg.TIMEOUT))
    raw = (msg or {}).get("abstract", "")
    return {"doi": doi, "abstract": crossref.clean_jats(raw) if raw else ""}


# ── Task status + SSE stream ──────────────────────────────────────────────────

@app.get("/api/tasks/{tid}")
async def api_task(tid: str):
    t = _tasks.get(tid)
    if not t:
        raise HTTPException(404)
    return {"task_id": tid, "status": t["status"],
            "label": t.get("label", ""), "result": t["result"], "error": t["error"]}


@app.get("/api/tasks/{tid}/stream")
async def api_task_stream(tid: str, request: Request):
    t = _tasks.get(tid)
    if not t:
        raise HTTPException(404)
    q = t["queue"]

    async def generate():
        loop = asyncio.get_event_loop()
        while True:
            if await request.is_disconnected():
                break
            try:
                msg = await loop.run_in_executor(None, lambda: q.get(timeout=0.4))
                if msg is None:   # sentinel — task finished
                    yield "data: " + json.dumps({
                        "type": "done", "status": t["status"], "error": t.get("error"),
                        "result": t.get("result"),
                    }) + "\n\n"
                    break
                yield "data: " + json.dumps(msg) + "\n\n"
            except _queue.Empty:
                yield "data: " + json.dumps({"type": "heartbeat"}) + "\n\n"
            except Exception:
                break

    return StreamingResponse(generate(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ── Update (OpenAlex check) ───────────────────────────────────────────────────

class UpdateReq(BaseModel):
    days: int | None = None


@app.get("/api/update_default")
async def api_update_default():
    """Default look-back window = days since the newest paper in the core."""
    days, newest = bib_utils.default_lookback_days(cfg.CORE_BIB, cfg.DAYS_LOOKBACK)
    return {"days": days, "newest_core": newest}


@app.post("/api/update")
async def api_update(req: UpdateReq):
    srv = _load_srv()
    days = req.days or bib_utils.default_lookback_days(cfg.CORE_BIB, cfg.DAYS_LOOKBACK)[0]

    def _do(days=days):
        core_dois = bib_utils.load_dois(cfg.CORE_BIB)
        state = monitor.load_state(cfg.STATE_FILE)
        failed: dict = {}
        new_papers = monitor.check_new_citations(
            core_dois, state, email=cfg.OPENALEX_EMAIL,
            days_lookback=days, delay=cfg.REQUEST_DELAY, failed=failed,
        )
        monitor.save_state(cfg.STATE_FILE, state)
        known = set(bib_utils.load_dois(cfg.CORE_BIB)) | set(bib_utils.load_dois(cfg.LEVEL2_IN_BIB))
        skipped = set(BuildState(cfg.BUILD_STATE).d.get("skipped_dois", []))
        new_papers, dstats = monitor.dedupe_papers(new_papers, known=known, skipped=skipped)
        if monitor.describe_dedupe(dstats):
            print(monitor.describe_dedupe(dstats))
        if new_papers:
            try:
                monitor.write_report(new_papers, cfg.REPORT_FILE)
            except AttributeError:
                with open(cfg.REPORT_FILE, "w", encoding="utf-8") as _f:
                    _f.write(f"# New Citations Report\n\n{len(new_papers)} new papers found.\n\n")
                    for _p in new_papers:
                        _f.write(f"- **{_p.get('title','Untitled')}** ({_p.get('date','')})\n"
                                 f"  DOI: {_p.get('doi','n/a')}\n\n")
        if failed:
            # Don't advance last_update: the next check then covers the gap.
            print(f"⚠  {len(failed)} core paper(s) could not be checked (network error). "
                  "last-update date NOT advanced; run the update again when online.")
        else:
            s = _load_srv()
            s["last_update"] = date.today().isoformat()
            _save_srv(s)
        return new_papers

    return {"task_id": _launch(f"Checking OpenAlex ({days} days)", _do)}


# ── Triage (apply UI decisions) ───────────────────────────────────────────────

class TriageAction(BaseModel):
    doi: str
    action: str        # "core" | "l2in" | "skip"
    title: str = ""
    authors: str = ""
    date: str = ""
    venue: str = ""
    cited_doi: str = ""


class TriageReq(BaseModel):
    actions: list[TriageAction]


@app.post("/api/triage")
async def api_triage(req: TriageReq):
    actions = req.actions   # capture for closure

    def _do():
        # Same DOI may arrive twice (or in different spellings): keep one action each,
        # with "core" beating "l2in" beating "skip".
        rank = {"core": 2, "l2in": 1}
        best: dict[str, TriageAction] = {}
        for a in actions:
            a.doi = bib_utils.canon_doi(a.doi)
            if a.doi and (a.doi not in best or rank.get(a.action, 0) > rank.get(best[a.doi].action, 0)):
                best[a.doi] = a
        acts = list(best.values())
        rejected = [a.doi for a in acts if a.action == "skip"]
        if rejected:
            bs = BuildState(cfg.BUILD_STATE)
            bs.set_list("skipped_dois", set(bs.d.get("skipped_dois", [])) | set(rejected))
            bs.save()
        if not any(a.action in ("core", "l2in") for a in acts):
            print(f"Recorded {len(rejected)} skipped paper(s); nothing to add.")
            return {"l2in_added": 0, "core_added": 0}
        to_core = [a for a in acts if a.action == "core" and a.doi]
        to_l2in = [a for a in acts if a.action == "l2in" and a.doi]
        already_core  = set(bib_utils.load_dois(cfg.CORE_BIB))
        already_l2in  = set(bib_utils.load_dois(cfg.LEVEL2_IN_BIB))
        full_bib      = _load_full_bibtex()

        def _get_bib(a: TriageAction) -> str | None:
            # Try existing files first, then CrossRef, then stub
            if a.doi in full_bib:
                return full_bib[a.doi]
            bib = crossref.fetch_bibtex(a.doi, email=cfg.CROSSREF_EMAIL,
                                        timeout=cfg.TIMEOUT, max_retries=cfg.MAX_RETRIES)
            if bib:
                msg = crossref.fetch_message(a.doi, email=cfg.CROSSREF_EMAIL, timeout=cfg.TIMEOUT)
                if msg:
                    ab = msg.get("abstract", "")
                    if ab:
                        bib = bib_utils.inject_field(bib, "abstract", crossref.clean_jats(ab))
                return bib
            if a.doi:
                key  = a.doi.replace("/", "_").replace(".", "_")
                year = (a.date or "")[:4]
                return (f"@article{{{key},\n  title   = {{{a.title}}},\n"
                        f"  author  = {{{a.authors}}},\n  year    = {{{year}}},\n"
                        f"  journal = {{{a.venue}}},\n  doi     = {{{a.doi}}},\n}}")
            return None

        # Write L2-In (all citing papers, including those being promoted)
        l2in_added = 0
        for a in to_core + to_l2in:
            if a.doi not in already_l2in:
                bib = _get_bib(a)
                if bib:
                    with open(cfg.LEVEL2_IN_BIB, "a", encoding="utf-8") as f:
                        f.write(bib + "\n\n")
                    l2in_added += 1
                    already_l2in.add(a.doi)
                time.sleep(cfg.REQUEST_DELAY)

        # Write core
        core_added = 0
        new_core_dois = []
        for a in to_core:
            if a.doi not in already_core:
                bib = _get_bib(a)
                if bib:
                    with open(cfg.CORE_BIB, "a", encoding="utf-8") as f:
                        f.write(bib + "\n\n")
                    core_added += 1
                    already_core.add(a.doi)
                    new_core_dois.append(a.doi)
                time.sleep(cfg.REQUEST_DELAY)

        print(f"Added {l2in_added} to L2-In, {core_added} to core.")

        # Discover L2-Out for new core papers
        if new_core_dois:
            print(f"\nDiscovering L2-Out refs for {len(new_core_dois)} new core papers…")
            core_set = set(bib_utils.load_dois(cfg.CORE_BIB))
            already_l2out = set(bib_utils.load_dois(cfg.LEVEL2_OUT_BIB))
            l2_seen = set(already_l2out)
            to_fetch = []
            for doi in new_core_dois:
                msg  = crossref.fetch_message(doi, email=cfg.CROSSREF_EMAIL, timeout=cfg.TIMEOUT)
                refs = crossref.get_ref_dois(msg) if msg else []
                new  = [r for r in refs if r not in core_set and r not in l2_seen]
                for r in new:
                    l2_seen.add(r)
                    to_fetch.append(r)
                print(f"  {doi} → +{len(new)} L2-Out")
                time.sleep(cfg.REQUEST_DELAY)
            print(f"Fetching BibTeX for {len(to_fetch)} L2-Out refs…")
            with open(cfg.LEVEL2_OUT_BIB, "a", encoding="utf-8") as f:
                for ref_doi in to_fetch:
                    bib = crossref.fetch_bibtex(ref_doi, email=cfg.CROSSREF_EMAIL,
                                                timeout=cfg.TIMEOUT)
                    if bib:
                        f.write(bib + "\n\n")
                        f.flush()
                    time.sleep(cfg.REQUEST_DELAY)

        # Rebuild graph + metrics
        _rebuild_graph_and_metrics()
        return {"l2in_added": l2in_added, "core_added": core_added}

    return {"task_id": _launch("Applying triage decisions", _do)}


# ── Promote individual node to L1 ─────────────────────────────────────────────

class PromoteReq(BaseModel):
    doi: str


class PromoteManyReq(BaseModel):
    dois: list[str]


def _promote_many(dois: list[str]) -> dict:
    """
    Promote several papers to core in ONE pass: append their BibTeX to the core
    .bib, discover each one's references (L2-Out) once, then rebuild graph +
    metrics a single time. Used by both the cart and the single-paper endpoint.
    """
    from lit_network.cache import get_message

    wanted = list(dict.fromkeys(bib_utils.normalize(d) for d in dois if d))
    already_core = set(bib_utils.load_dois(cfg.CORE_BIB))
    skipped = [d for d in wanted if d in already_core]
    todo = [d for d in wanted if d not in already_core]
    print(f"Promoting {len(todo)} paper(s) to core ({len(skipped)} already core).")

    bib_map = _load_full_bibtex()
    added, failed = [], []
    for d in todo:
        bib = bib_map.get(d)
        if not bib:
            bib = crossref.fetch_bibtex(d, email=cfg.CROSSREF_EMAIL,
                                        timeout=cfg.TIMEOUT, max_retries=cfg.MAX_RETRIES)
            time.sleep(cfg.REQUEST_DELAY)
        if not bib:
            print(f"⚠  Could not get BibTeX for {d}; not promoted.")
            failed.append(d)
            continue
        with open(cfg.CORE_BIB, "a", encoding="utf-8") as f:
            f.write(bib + "\n\n")
        added.append(d)
        print(f"  ✓ {d} added to core")

    if added:
        cache = MessageCache(cfg.CACHE_FILE)
        core_set = set(bib_utils.load_dois(cfg.CORE_BIB))
        l2_seen = set(bib_utils.load_dois(cfg.LEVEL2_OUT_BIB)) | set(bib_utils.load_dois(cfg.LEVEL2_IN_BIB))
        new_refs: list[str] = []
        print(f"\nDiscovering references of {len(added)} new core paper(s)…")
        try:
            for d in added:
                rec, _ = get_message(d, cache, cfg.CROSSREF_EMAIL, cfg.TIMEOUT, cfg.MAX_RETRIES)
                fresh = [r for r in (rec["refs"] if rec else [])
                         if r not in core_set and r not in l2_seen]
                for r in fresh:
                    l2_seen.add(r)
                    new_refs.append(r)
                print(f"  {d} → +{len(fresh)} new L2-Out")
        finally:
            cache.flush()
        print(f"Fetching BibTeX for {len(new_refs)} new L2-Out papers…")
        with open(cfg.LEVEL2_OUT_BIB, "a", encoding="utf-8") as f:
            for r in new_refs:
                b = crossref.fetch_bibtex(r, email=cfg.CROSSREF_EMAIL, timeout=cfg.TIMEOUT)
                if b:
                    f.write(b + "\n\n")
                    f.flush()
                time.sleep(cfg.REQUEST_DELAY)
        _rebuild_graph_and_metrics()
    else:
        print("Nothing to add; graph unchanged.")
    return {"added": added, "skipped": skipped, "failed": failed}


@app.post("/api/promote")
async def api_promote(req: PromoteReq):
    return {"task_id": _launch("Promoting 1 paper to core", _promote_many, [req.doi])}


@app.post("/api/promote_batch")
async def api_promote_batch(req: PromoteManyReq):
    """Promote everything in the cart at once (single rebuild)."""
    if not req.dois:
        raise HTTPException(400, "Cart is empty.")
    return {"task_id": _launch(f"Promoting {len(req.dois)} papers to core",
                               _promote_many, list(req.dois))}


# ── Full rebuild ──────────────────────────────────────────────────────────────

@app.post("/api/rebuild")
async def api_rebuild():
    def _do():
        _rebuild_graph_and_metrics(full=True)
    return {"task_id": _launch("Rebuilding full graph", _do)}


def _wire(G, nodes=None):
    """wire_edges with the shared CrossRef cache (only uncached DOIs hit the network)."""
    cache = MessageCache(cfg.CACHE_FILE)
    failures: list = []
    try:
        G = graph_builder.wire_edges(
            G, nodes=nodes, email=cfg.CROSSREF_EMAIL,
            delay=cfg.REQUEST_DELAY, timeout=cfg.TIMEOUT, cache=cache,
            workers=cfg.CROSSREF_WORKERS if cfg.CROSSREF_EMAIL else 1,
            max_retries=cfg.MAX_RETRIES,
            max_consecutive_errors=cfg.MAX_CONSECUTIVE_ERRORS, failures=failures)
    finally:
        cache.flush()
    if failures:
        print(f"⚠  {len(failures)} reference list(s) not fetched (network). Re-run the rebuild to retry.")
    return G


def _rebuild_graph_and_metrics(full: bool = False) -> None:
    """Shared rebuild logic used by triage, promote, and the rebuild endpoint."""
    print("\nBuilding graph nodes from .bib files…")
    G = graph_builder.build_graph_from_bibs(
        cfg.CORE_BIB, cfg.LEVEL2_OUT_BIB, cfg.LEVEL2_IN_BIB)
    print(f"  {G.number_of_nodes()} nodes loaded.")
    if full:
        print("Wiring edges via CrossRef (cached lists reused; only uncached DOIs are fetched)…")
        G = _wire(G)
    else:
        # Incremental: only wire nodes missing from the existing graph
        existing = _load_graph()
        if existing is None:
            print("No existing graph — wiring all edges…")
            G = _wire(G)
        else:
            # Copy existing edges
            for src, tgt, data in existing.edges(data=True):
                if src in G and tgt in G:
                    G.add_edge(src, tgt, **data)
            new_nodes = [n for n in G.nodes() if n not in existing]
            if new_nodes:
                print(f"Wiring edges for {len(new_nodes)} new nodes…")
                G = _wire(G, nodes=new_nodes)
    cfg.GRAPH_FILE.parent.mkdir(parents=True, exist_ok=True)
    nx.write_graphml(G, cfg.GRAPH_FILE)
    print(f"Graph saved → '{cfg.GRAPH_FILE}'")
    print("\nComputing metrics…")
    m = metrics.compute(G)
    rows = metrics.to_rows(G, m)
    metrics.save_csv(rows, cfg.METRICS_CSV)
    try:
        graph_builder.print_summary(G)
    except AttributeError:
        print(f"Graph: {G.number_of_nodes()} nodes, {G.number_of_edges()} edges")
    print("✅  Done.")


# ── Export endpoints ──────────────────────────────────────────────────────────

@app.get("/api/export/bib")
async def export_bib(layer: str = "all"):
    path_map = {"l1": cfg.CORE_BIB, "l2out": cfg.LEVEL2_OUT_BIB, "l2in": cfg.LEVEL2_IN_BIB}
    if layer in path_map:
        p = path_map[layer]
        if not p.exists():
            raise HTTPException(404)
        return FileResponse(p, media_type="application/x-bibtex", filename=p.name)
    combined = "\n\n".join(
        p.read_text(encoding="utf-8") for p in path_map.values() if p.exists())
    return StreamingResponse(io.BytesIO(combined.encode()), media_type="application/x-bibtex",
                             headers={"Content-Disposition": "attachment; filename=all_papers.bib"})


@app.get("/api/export/csv")
async def export_csv():
    if not cfg.METRICS_CSV.exists():
        raise HTTPException(404, "No metrics CSV yet. Run build first.")
    return FileResponse(cfg.METRICS_CSV, media_type="text/csv", filename="graph_metrics.csv")


@app.get("/api/export/graphml")
async def export_graphml():
    if not cfg.GRAPH_FILE.exists():
        raise HTTPException(404, "No graph yet. Run build first.")
    return FileResponse(cfg.GRAPH_FILE, media_type="application/xml",
                        filename="citation_network.graphml")


# ── Static SPA ────────────────────────────────────────────────────────────────

STATIC_DIR = Path(__file__).parent / "static"
STATIC_DIR.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
async def root():
    idx = STATIC_DIR / "index.html"
    if not idx.exists():
        return JSONResponse({"error": "static/index.html not found"}, status_code=500)
    return FileResponse(idx)


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    import uvicorn

    p = argparse.ArgumentParser(description="LitNetwork UI server")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--data-dir", default=None, metavar="PATH",
                   help="Project folder (default: ./data or $LITNET_DATA_DIR). Can also be changed in the UI.")
    args = p.parse_args()
    if args.data_dir:
        folder = Path(args.data_dir).expanduser()
        cfg.set_data_dir(folder if folder.is_absolute() else (_ORIG_CWD / folder).resolve())
    print(f"📁 Project folder: {Path(cfg.DATA_DIR).resolve()}")

    import importlib.util
    miss = [m for m in ("numpy", "scipy") if importlib.util.find_spec(m) is None]
    if miss:
        raise SystemExit(f"Missing package(s): {', '.join(miss)}. "
                         "Run: pip install -r requirements.txt")

    if not args.no_browser:
        def _open():
            time.sleep(1.5)
            webbrowser.open(f"http://{args.host}:{args.port}")
        threading.Thread(target=_open, daemon=True).start()

    print(f"\n🔬 LitNetwork  →  http://{args.host}:{args.port}")
    print("   Press Ctrl+C to stop.\n")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
