"""
server.py — Local web server and API for the LitNetwork UI.

Usage:
    python server.py                        # http://localhost:8000
    python server.py --port 8080
    python server.py --host 0.0.0.0 --no-browser
"""

import argparse
import asyncio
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
os.chdir(Path(__file__).parent)

import networkx as nx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import config as cfg
from lit_network import bib_utils, crossref, graph_builder, metrics, monitor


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


# ── Graph API endpoint ────────────────────────────────────────────────────────

@app.get("/api/graph")
async def api_graph():
    G = _load_graph()
    if G is None:
        return JSONResponse(status_code=404, content={
            "error": "No graph found. Run 'python main.py build' first."})

    extras = _load_extras()
    metric_data = _load_metrics_csv()

    nodes, edges = [], []
    for doi, data in G.nodes(data=True):
        m = metric_data.get(doi, {})
        ex = extras.get(doi, {})
        nodes.append({"data": {
            "id": doi, "doi": doi,
            "level":     int(data.get("level", 1)),
            "title":     data.get("title", doi),
            "year":      data.get("year", ""),
            "journal":   data.get("journal", ""),
            "authors":   ex.get("authors", ""),
            "abstract":  ex.get("abstract", ""),
            "in_degree":       m.get("in_degree", 0),
            "out_degree":      m.get("out_degree", 0),
            "pagerank":        m.get("pagerank", 0),
            "authority_score": m.get("authority_score", 0),
            "hub_score":       m.get("hub_score", 0),
            "betweenness":     m.get("betweenness", 0),
            "closeness":       m.get("closeness", 0),
            "k_core":          m.get("k_core", 0),
        }})
    for src, tgt, data in G.edges(data=True):
        edges.append({"data": {
            "id": f"{src}__{tgt}",
            "source": src, "target": tgt,
            "edge_type": data.get("edge_type", ""),
        }})

    l1    = sum(1 for _, d in G.nodes(data=True) if d.get("level") == 1)
    l2out = sum(1 for _, d in G.nodes(data=True) if d.get("level") == 2)
    l3in  = sum(1 for _, d in G.nodes(data=True) if d.get("level") == 3)
    srv   = _load_srv()
    return {
        "elements": {"nodes": nodes, "edges": edges},
        "stats": {"total_nodes": G.number_of_nodes(), "total_edges": G.number_of_edges(),
                  "l1_core": l1, "l2_out": l2out, "l3_in": l3in},
        "last_update": srv.get("last_update"),
    }


# ── BibTeX / abstract endpoints ───────────────────────────────────────────────

@app.get("/api/bibtex/{doi:path}")
async def api_bibtex(doi: str):
    doi = bib_utils.normalize(doi)
    bib_map = _load_full_bibtex()
    entry = bib_map.get(doi)
    if not entry:
        raise HTTPException(404, f"No BibTeX for {doi}")
    return {"doi": doi, "bibtex": entry}


@app.get("/api/abstract/{doi:path}")
async def api_abstract(doi: str):
    doi = bib_utils.normalize(doi)
    # Check bib files first (fast)
    extras = _load_extras()
    if doi in extras and extras[doi].get("abstract"):
        return {"doi": doi, "abstract": extras[doi]["abstract"]}
    # Fetch from CrossRef (slow, done on demand)
    msg = crossref.fetch_message(doi, email=cfg.CROSSREF_EMAIL, timeout=cfg.TIMEOUT)
    abstract = ""
    if msg:
        raw = msg.get("abstract", "")
        if raw:
            abstract = crossref.clean_jats(raw)
    return {"doi": doi, "abstract": abstract}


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


@app.post("/api/update")
async def api_update(req: UpdateReq):
    srv = _load_srv()
    days = req.days
    if days is None:
        if srv.get("last_update"):
            last = date.fromisoformat(srv["last_update"])
            days = max((date.today() - last).days + 1, cfg.DAYS_LOOKBACK)
        else:
            days = cfg.DAYS_LOOKBACK

    def _do(days=days):
        core_dois = bib_utils.load_dois(cfg.CORE_BIB)
        state = monitor.load_state(cfg.STATE_FILE)
        new_papers = monitor.check_new_citations(
            core_dois, state, email=cfg.OPENALEX_EMAIL,
            days_lookback=days, delay=cfg.REQUEST_DELAY,
        )
        monitor.save_state(cfg.STATE_FILE, state)
        if new_papers:
            try:
                monitor.write_report(new_papers, cfg.REPORT_FILE)
            except AttributeError:
                with open(cfg.REPORT_FILE, "w", encoding="utf-8") as _f:
                    _f.write(f"# New Citations Report\n\n{len(new_papers)} new papers found.\n\n")
                    for _p in new_papers:
                        _f.write(f"- **{_p.get('title','Untitled')}** ({_p.get('date','')})\n"
                                 f"  DOI: {_p.get('doi','n/a')}\n\n")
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
        to_core = [a for a in actions if a.action == "core" and a.doi]
        to_l2in = [a for a in actions if a.action == "l2in" and a.doi]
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


@app.post("/api/promote")
async def api_promote(req: PromoteReq):
    doi = req.doi

    def _do():
        d = bib_utils.normalize(doi)
        already_core = set(bib_utils.load_dois(cfg.CORE_BIB))
        if d in already_core:
            print(f"{d} is already in core.")
            return {"added": False}
        # Reuse existing BibTeX if present, else fetch
        bib_map = _load_full_bibtex()
        bib = bib_map.get(d) or crossref.fetch_bibtex(
            d, email=cfg.CROSSREF_EMAIL, timeout=cfg.TIMEOUT)
        if not bib:
            print(f"⚠  Could not fetch BibTeX for {d}")
            return {"added": False, "error": "BibTeX not available"}
        with open(cfg.CORE_BIB, "a", encoding="utf-8") as f:
            f.write(bib + "\n\n")
        print(f"Added {d} to core.")
        # Discover new L2-Out refs
        core_set = set(bib_utils.load_dois(cfg.CORE_BIB))
        already_l2out = set(bib_utils.load_dois(cfg.LEVEL2_OUT_BIB))
        msg  = crossref.fetch_message(d, email=cfg.CROSSREF_EMAIL, timeout=cfg.TIMEOUT)
        refs = [r for r in (crossref.get_ref_dois(msg) if msg else [])
                if r not in core_set and r not in already_l2out]
        print(f"Discovered {len(refs)} new L2-Out refs.")
        time.sleep(cfg.REQUEST_DELAY)
        with open(cfg.LEVEL2_OUT_BIB, "a", encoding="utf-8") as f:
            for r in refs:
                b = crossref.fetch_bibtex(r, email=cfg.CROSSREF_EMAIL, timeout=cfg.TIMEOUT)
                if b:
                    f.write(b + "\n\n")
                    f.flush()
                time.sleep(cfg.REQUEST_DELAY)
        _rebuild_graph_and_metrics()
        return {"added": True}

    return {"task_id": _launch(f"Promoting {doi[:30]} to core", _do)}


# ── Full rebuild ──────────────────────────────────────────────────────────────

@app.post("/api/rebuild")
async def api_rebuild():
    def _do():
        _rebuild_graph_and_metrics(full=True)
    return {"task_id": _launch("Rebuilding full graph", _do)}


def _rebuild_graph_and_metrics(full: bool = False) -> None:
    """Shared rebuild logic used by triage, promote, and the rebuild endpoint."""
    print("\nBuilding graph nodes from .bib files…")
    G = graph_builder.build_graph_from_bibs(
        cfg.CORE_BIB, cfg.LEVEL2_OUT_BIB, cfg.LEVEL2_IN_BIB)
    print(f"  {G.number_of_nodes()} nodes loaded.")
    if full:
        print("Wiring ALL edges via CrossRef (this may take a while)…")
        G = graph_builder.wire_edges(
            G, email=cfg.CROSSREF_EMAIL,
            delay=cfg.REQUEST_DELAY, timeout=cfg.TIMEOUT)
    else:
        # Incremental: only wire nodes missing from the existing graph
        existing = _load_graph()
        if existing is None:
            print("No existing graph — wiring all edges…")
            G = graph_builder.wire_edges(
                G, email=cfg.CROSSREF_EMAIL,
                delay=cfg.REQUEST_DELAY, timeout=cfg.TIMEOUT)
        else:
            # Copy existing edges
            for src, tgt, data in existing.edges(data=True):
                if src in G and tgt in G:
                    G.add_edge(src, tgt, **data)
            new_nodes = [n for n in G.nodes() if n not in existing]
            if new_nodes:
                print(f"Wiring edges for {len(new_nodes)} new nodes…")
                G = graph_builder.wire_edges(
                    G, nodes=new_nodes,
                    email=cfg.CROSSREF_EMAIL,
                    delay=cfg.REQUEST_DELAY, timeout=cfg.TIMEOUT)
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
    args = p.parse_args()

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
