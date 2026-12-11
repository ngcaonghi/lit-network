"""
metrics.py — Graph-theoretic measures for literature review.

Why these metrics?
──────────────────
in_degree         Raw citation count within your set.
                  → Identifies "foundational" papers everyone builds on.

out_degree        How many papers in the set this paper cites.
                  → High values flag review/survey papers or broad methodological
                    contributions that draw from many sub-areas.

pagerank          Prestige-weighted influence. A paper cited by other highly-cited
                  papers scores higher than one cited only by peripheral papers.
                  → Best single importance metric for citation networks (the
                    algorithm was directly inspired by Garfield's citation analysis).
                  → Use this as your primary ranking signal.

authority_score   HITS: papers cited by many "hub" papers (papers that cite widely).
                  → Highlights key empirical or theoretical contributions.

hub_score         HITS: papers that cite many "authorities".
                  → Survey papers, methods reviews, interdisciplinary bridges.

betweenness       Fraction of shortest paths between all paper-pairs that pass
                  through this node.
                  → Papers bridging otherwise disconnected sub-communities.
                    High betweenness + low in-degree often = methodological connector
                    or interdisciplinary paper worth reading carefully.

closeness         Inverse of average distance to all other papers.
                  → Thematically central papers; removing them would most disrupt
                    the coherence of the network.

k_core            Maximum k such that this paper belongs to a subgraph where every
                  node has degree ≥ k (computed on the undirected projection).
                  → Core-periphery structure: high k-core = dense inner hub.
                    Use to distinguish foundational papers (high k-core) from
                    peripheral or very recent papers (low k-core).

Note: eigenvector centrality is intentionally omitted. It rarely converges for
DAGs (the typical structure of citation networks). PageRank supersedes it.
"""

import csv
import networkx as nx
from pathlib import Path


# ── Computation ───────────────────────────────────────────────────────────────

def compute(G: nx.DiGraph) -> dict[str, dict]:
    """
    Compute the full metric suite on G.
    Returns {metric_name: {doi: value}}.
    """
    n = G.number_of_nodes()
    m: dict[str, dict] = {}

    # ── Degree ────────────────────────────────────────────────────────────────
    m["in_degree"]  = dict(G.in_degree())
    m["out_degree"] = dict(G.out_degree())

    # ── PageRank ──────────────────────────────────────────────────────────────
    m["pagerank"] = nx.pagerank(G, alpha=0.85, max_iter=300)

    # ── HITS ──────────────────────────────────────────────────────────────────
    try:
        hubs, auths = nx.hits(G, max_iter=300)
        m["hub_score"]       = hubs
        m["authority_score"] = auths
    except nx.PowerIterationFailedConvergence:
        print("  ⚠ HITS did not converge — scores set to 0.")
        m["hub_score"]       = {n: 0.0 for n in G.nodes()}
        m["authority_score"] = {n: 0.0 for n in G.nodes()}

    # ── Betweenness ───────────────────────────────────────────────────────────
    # Approximate for large graphs to keep runtime reasonable.
    if n > 500:
        k = min(200, n)
        print(f"  (betweenness: using k={k} pivot approximation for {n} nodes)")
        m["betweenness"] = nx.betweenness_centrality(G, k=k, normalized=True)
    else:
        m["betweenness"] = nx.betweenness_centrality(G, normalized=True)

    # ── Closeness ─────────────────────────────────────────────────────────────
    m["closeness"] = nx.closeness_centrality(G)

    # ── K-core (undirected projection) ────────────────────────────────────────
    Gu = G.to_undirected()
    core_numbers = nx.core_number(Gu)
    m["k_core"] = core_numbers

    return m


# ── Output helpers ────────────────────────────────────────────────────────────

def to_rows(G: nx.DiGraph, m: dict[str, dict]) -> list[dict]:
    """
    Merge node metadata with computed metrics into a flat list of dicts,
    one row per paper. Ready for CSV export or pandas.
    """
    rows = []
    for doi, data in G.nodes(data=True):
        row = {
            "doi":     doi,
            "level":   data.get("level", ""),
            "title":   (data.get("title") or "")[:120],
            "year":    data.get("year", ""),
            "journal": data.get("journal", ""),
        }
        for metric, values in m.items():
            v = values.get(doi, 0)
            row[metric] = round(v, 6) if isinstance(v, float) else v
        rows.append(row)
    # Sort by PageRank descending by default
    rows.sort(key=lambda r: r.get("pagerank", 0), reverse=True)
    return rows


def save_csv(rows: list[dict], path: Path) -> None:
    """Write metrics to a CSV file."""
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    print(f"  Metrics CSV → '{path}'")


def print_summary(G: nx.DiGraph, m: dict[str, dict], top_n: int = 10) -> None:
    """Print ranked tables for each metric to stdout."""

    def _top(metric: str, label: str) -> None:
        ranked = sorted(m[metric].items(), key=lambda x: x[1], reverse=True)
        print(f"\n  ── Top {top_n} by {label} ──")
        for doi, val in ranked[:top_n]:
            lvl = G.nodes[doi].get("level", "?")
            t   = (G.nodes[doi].get("title") or doi)[:55]
            fmt = f"{val:>8.4f}" if isinstance(val, float) else f"{val:>8}"
            print(f"    {fmt}  [L{lvl}]  {t}")

    print(f"\n{'='*70}")
    print(f"  GRAPH METRICS — {G.number_of_nodes()} nodes, {G.number_of_edges()} edges")
    print(f"{'='*70}")

    _top("in_degree",       "In-degree (most cited within set)")
    _top("pagerank",        "PageRank (prestige-weighted influence)")
    _top("authority_score", "HITS Authority (cited by important surveys)")
    _top("hub_score",       "HITS Hub (cites many important papers = surveys/reviews)")
    _top("betweenness",     "Betweenness (bridges between sub-communities)")
    _top("closeness",       "Closeness (thematic centrality)")
    _top("k_core",          "K-core (core-periphery depth)")
