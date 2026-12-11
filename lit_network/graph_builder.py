"""
graph_builder.py — Build and wire the citation NetworkX DiGraph.

Layer convention
----------------
  level = 1  →  core papers        (references.bib)
  level = 2  →  level2_out papers  (papers cited by core, outgoing)
  level = 3  →  level2_in  papers  (papers citing core, incoming)
"""

import time
import networkx as nx
from pathlib import Path

from .bib_utils import load_records
from .crossref import fetch_message, get_ref_dois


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
) -> nx.DiGraph:
    """
    For each node in `nodes` (default: all nodes in G), query CrossRef for its
    reference list and add directed edges to any targets already in G.

    Pass a subset of nodes for incremental updates — only new nodes need wiring.
    Existing edges in G are preserved.

    Edge attribute `edge_type` encodes the layer pair, e.g. 'L3->L1'.
    """
    if nodes is None:
        nodes = list(G.nodes())

    all_dois = set(G.nodes())
    n = len(nodes)
    not_found, no_refs = [], []

    for i, doi in enumerate(nodes, 1):
        lvl = G.nodes[doi].get("level", "?")
        print(f"[{i:>4}/{n}] [L{lvl}] {doi}", end="  ")

        msg = fetch_message(doi, email=email, timeout=timeout)
        if msg is None:
            not_found.append(doi)
            print("⚠ not in CrossRef")
            time.sleep(delay)
            continue

        ref_dois = get_ref_dois(msg)
        matched  = [r for r in ref_dois if r in all_dois and r != doi]

        for target in matched:
            src_lvl = G.nodes[doi].get("level", "?")
            tgt_lvl = G.nodes[target].get("level", "?")
            G.add_edge(doi, target, edge_type=f"L{src_lvl}->L{tgt_lvl}")

        if not ref_dois:
            no_refs.append(doi)
            print("✓ no refs in CrossRef")
        else:
            print(f"✓ CrossRef refs: {len(ref_dois)} | matched in graph: {len(matched)}")

        time.sleep(delay)

    print(f"\n  Not in CrossRef : {len(not_found)}")
    print(f"  No refs returned: {len(no_refs)}")
    return G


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
