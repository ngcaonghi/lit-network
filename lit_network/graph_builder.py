"""
graph_builder.py — Build and wire the citation NetworkX DiGraph.

Layer convention
----------------
  level = 1  →  core papers        (references.bib)
  level = 2  →  level2_out papers  (papers cited by core, outgoing)
  level = 3  →  level2_in  papers  (papers citing core, incoming)
"""

import threading
import time
import networkx as nx
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

from .bib_utils import load_records
from .cache import MessageCache, get_message


# ── Graph construction ────────────────────────────────────────────────────────

def build_graph_from_bibs(
    core_bib:   Path,
    l2_out_bib: Path,
    l2_in_bib:  Path,
) -> nx.DiGraph:
    """
    Load all three .bib files and populate a DiGraph with node metadata.
    Edges are NOT added here; call wire_edges() separately.

    When a DOI appears in multiple layers, higher-priority layers win:
    core (L1) > l2_in (L3) > l2_out (L2).
    """
    l1     = load_records(core_bib,   level=1)
    l2_out = load_records(l2_out_bib, level=2)
    l2_in  = load_records(l2_in_bib,  level=3)

    combined = {**l2_out, **l2_in, **l1}   # later entries overwrite; L1 wins

    G = nx.DiGraph()
    for nd, meta in combined.items():
        G.add_node(nd, **meta)

    return G


# ── Edge wiring via CrossRef ──────────────────────────────────────────────────

def wire_edges(
    G: nx.DiGraph,
    nodes: list[str] | None = None,
    email: str = "",
    delay: float = 0.5,
    timeout: int = 20,
    cache: MessageCache | None = None,
    workers: int = 1,
    max_retries: int = 3,
    max_consecutive_errors: int = 8,
    checkpoint: Callable[[nx.DiGraph], None] | None = None,
    checkpoint_every: int = 100,
    failures: list | None = None,
) -> nx.DiGraph:
    """
    Add citation edges to G using CrossRef reference lists.

    * Reference lists come from `cache` when present; only DOIs missing from
      the cache hit the network (and are then cached). Re-running after an
      interruption or a new core paper therefore only fetches what is missing.
    * `nodes` limits which DOIs may be *fetched* (default: all). Edge matching,
      however, always covers every node whose list is cached, so an older paper
      that cites a newly added paper gets its edge for free.
    * `workers` > 1 fetches in parallel (polite pool: use ≤ 3).
    * After `max_consecutive_errors` network errors in a row the run stops
      cleanly (you're probably offline); progress is kept.
    * `failures`, if given, receives the DOIs that could not be fetched.

    Edge attribute `edge_type` encodes the layer pair, e.g. 'L3->L1'.
    """
    if cache is None:
        cache = MessageCache(None)
    if nodes is None:
        nodes = list(G.nodes())

    to_fetch = [d for d in nodes if d in G and cache.get(d) is None]
    n = len(to_fetch)
    print(f"  {len(nodes) - n} reference lists cached, {n} to fetch from CrossRef.")

    errors: list[str] = []
    not_found = 0
    stop = threading.Event()
    lock = threading.Lock()
    consec = [0]

    def work(doi: str) -> tuple[str, str]:
        if stop.is_set():
            return doi, "skipped"
        _, status = get_message(doi, cache, email, timeout, max_retries)
        with lock:
            if status == "error":
                consec[0] += 1
                if consec[0] >= max_consecutive_errors:
                    stop.set()
            else:
                consec[0] = 0
        time.sleep(delay)
        return doi, status

    done = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futures = [ex.submit(work, d) for d in to_fetch]
        for fut in as_completed(futures):
            doi, status = fut.result()
            if status == "skipped":
                errors.append(doi)
                continue
            done += 1
            lvl = G.nodes[doi].get("level", "?")
            mark = {"ok": "✓", "not_found": "⚠ not in CrossRef", "error": "✗ network error"}[status]
            print(f"[{done:>4}/{n}] [L{lvl}] {doi}  {mark}")
            if status == "not_found":
                not_found += 1
            elif status == "error":
                errors.append(doi)
            if checkpoint and done % checkpoint_every == 0:
                cache.flush()
                _match_edges(G, cache)
                checkpoint(G)

    cache.flush()
    _match_edges(G, cache)
    if checkpoint:
        checkpoint(G)

    if stop.is_set():
        print(f"\n⚠  Stopped after {max_consecutive_errors} consecutive network errors "
              f"(offline?). Progress is saved — re-run to continue.")
    if failures is not None:
        failures.extend(errors)
    no_refs = sum(1 for d in G.nodes() if (cache.get(d) or {}).get("s") == "ok"
                  and not cache.get(d)["refs"])
    print(f"\n  Not in CrossRef  : {not_found}")
    print(f"  No refs returned : {no_refs}")
    print(f"  Network failures : {len(errors)}"
          + ("  (re-run to retry just these)" if errors else ""))
    return G


def _match_edges(G: nx.DiGraph, cache: MessageCache) -> None:
    """Add edges for every node whose reference list is cached (no network)."""
    all_dois = set(G.nodes())
    for doi in all_dois:
        rec = cache.get(doi)
        if not rec or rec["s"] != "ok":
            continue
        src_lvl = G.nodes[doi].get("level", "?")
        for target in rec["refs"]:
            if target in all_dois and target != doi:
                tgt_lvl = G.nodes[target].get("level", "?")
                G.add_edge(doi, target, edge_type=f"L{src_lvl}->L{tgt_lvl}")


# ── Summary ───────────────────────────────────────────────────────────────────

def print_summary(G: nx.DiGraph) -> None:
    """Print a concise summary of node counts, edge counts, and top papers."""
    l1    = sum(1 for _, d in G.nodes(data=True) if d.get("level") == 1)
    l2out = sum(1 for _, d in G.nodes(data=True) if d.get("level") == 2)
    l2in  = sum(1 for _, d in G.nodes(data=True) if d.get("level") == 3)

    edge_counts: dict[str, int] = {}
    for _, _, data in G.edges(data=True):
        et = data.get("edge_type", "unknown")
        edge_counts[et] = edge_counts.get(et, 0) + 1

    print(f"\n{'='*65}")
    print(f"  Nodes : {G.number_of_nodes()} "
          f"(L1/core={l1}, L2/out={l2out}, L3/in={l2in})")
    print(f"  Edges : {G.number_of_edges()}")
    for et, cnt in sorted(edge_counts.items()):
        print(f"    {et:<14}: {cnt}")

    in_deg = sorted(G.in_degree(), key=lambda x: x[1], reverse=True)
    print(f"\n  Most cited (in-degree, top 10):")
    for nd, deg in in_deg[:10]:
        lvl = G.nodes[nd].get("level", "?")
        t   = (G.nodes[nd].get("title") or nd)[:58]
        print(f"    {deg:>3}×  [L{lvl}]  {t}")
