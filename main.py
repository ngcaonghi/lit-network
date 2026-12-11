"""
main.py — CLI driver for the citation network tool.

Subcommands
-----------
  build    Full build from references.bib:
             • discover L2-Out (papers cited by core) via CrossRef
             • discover L2-In  (papers citing core)  via OpenAlex
             • wire citation graph, compute & save metrics

  update   Incremental update:
             • check OpenAlex for new papers citing core (since last run)
             • interactive review: add to core or L2-In
             • incrementally extend the existing graph

  graph    Rebuild the full graph from existing .bib files
           (re-queries CrossRef for edge wiring)

  metrics  Compute & display metrics for the existing graph file

Usage
-----
  python main.py build
  python main.py update [--days N] [--no-review] [--no-rebuild]
  python main.py graph
  python main.py metrics [--top N]
"""

import argparse
import sys
import time
from pathlib import Path

import networkx as nx

import config as cfg
from lit_network import bib_utils, crossref, openalex, graph_builder, metrics, monitor


# ── Internal helpers ──────────────────────────────────────────────────────────

def _ensure_data() -> None:
    cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)


def _load_graph_or_none() -> nx.DiGraph | None:
    if not cfg.GRAPH_FILE.exists():
        return None
    print(f"Loading existing graph from '{cfg.GRAPH_FILE}'…")
    G = nx.read_graphml(cfg.GRAPH_FILE)
    # GraphML serializes all attrs as strings; restore numeric level
    for n in G.nodes():
        try:
            G.nodes[n]["level"] = int(G.nodes[n].get("level", 1))
        except (ValueError, TypeError):
            G.nodes[n]["level"] = 1
    return G


def _save_graph(G: nx.DiGraph) -> None:
    cfg.GRAPH_FILE.parent.mkdir(parents=True, exist_ok=True)
    nx.write_graphml(G, cfg.GRAPH_FILE)
    print(f"  Graph saved → '{cfg.GRAPH_FILE}'")


def _compute_and_save_metrics(G: nx.DiGraph, top_n: int = 10) -> None:
    print("\nComputing graph metrics…")
    m = metrics.compute(G)
    rows = metrics.to_rows(G, m)
    metrics.save_csv(rows, cfg.METRICS_CSV)
    metrics.print_summary(G, m, top_n=top_n)


def _fetch_bib_with_abstract(doi: str) -> str | None:
    """Fetch BibTeX + inject abstract from CrossRef. Returns None on failure."""
    bib = crossref.fetch_bibtex(doi, email=cfg.CROSSREF_EMAIL,
                                timeout=cfg.TIMEOUT, max_retries=cfg.MAX_RETRIES)
    if not bib:
        return None
    msg = crossref.fetch_message(doi, email=cfg.CROSSREF_EMAIL, timeout=cfg.TIMEOUT)
    if msg:
        abstract = msg.get("abstract")
        if abstract:
            bib = bib_utils.inject_field(bib, "abstract", crossref.clean_jats(abstract))
    return bib


def _openalex_stub(p: dict) -> str | None:
    """
    Generate a minimal BibTeX @article entry from OpenAlex metadata.
    Used as a fallback when CrossRef BibTeX is unavailable.
    """
    doi = p.get("doi", "").strip()
    if not doi:
        return None
    key  = doi.replace("/", "_").replace(".", "_")
    year = (p.get("date") or "")[:4]
    return (
        f"@article{{{key},\n"
        f"  title   = {{{p.get('title', 'Unknown title')}}},\n"
        f"  author  = {{{p.get('authors', '')}}},\n"
        f"  year    = {{{year}}},\n"
        f"  journal = {{{p.get('venue', '')}}},\n"
        f"  doi     = {{{doi}}},\n"
        f"}}"
    )


def _append_bib(path: Path, entries: list[str]) -> int:
    """Append BibTeX entries to `path`. Returns count written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with open(path, "a", encoding="utf-8") as f:
        for entry in entries:
            if entry:
                f.write(entry + "\n\n")
                f.flush()
                written += 1
    return written


# ── Build helpers ─────────────────────────────────────────────────────────────

def _discover_and_fetch_l2_out(source_dois: list[str]) -> None:
    """
    Discover papers cited by `source_dois` via CrossRef, then fetch their
    BibTeX + abstract and append to LEVEL2_OUT_BIB (resumable: skips already-saved).
    """
    core_set  = set(bib_utils.load_dois(cfg.CORE_BIB))
    already   = set(bib_utils.load_dois(cfg.LEVEL2_OUT_BIB))
    l2_seen   = set(already)
    to_fetch  = []

    print("Discovering cited DOIs via CrossRef…")
    for i, doi in enumerate(source_dois, 1):
        msg  = crossref.fetch_message(doi, email=cfg.CROSSREF_EMAIL, timeout=cfg.TIMEOUT)
        refs = crossref.get_ref_dois(msg) if msg else []
        new  = [r for r in refs if r not in core_set and r not in l2_seen]
        for r in new:
            l2_seen.add(r)
            to_fetch.append(r)
        print(f"  [{i:>3}/{len(source_dois)}] {doi} → +{len(new)} new "
              f"(total discovered: {len(to_fetch)})")
        time.sleep(cfg.REQUEST_DELAY)

    new_to_fetch = [d for d in to_fetch if d not in already]
    print(f"\nFetching BibTeX for {len(new_to_fetch)} papers "
          f"({len(already)} already in '{cfg.LEVEL2_OUT_BIB}')…\n")

    with open(cfg.LEVEL2_OUT_BIB, "a", encoding="utf-8") as f_out:
        for i, doi in enumerate(new_to_fetch, 1):
            print(f"  [{i:>4}/{len(new_to_fetch)}] {doi}", end="  ")
            bib = _fetch_bib_with_abstract(doi)
            if bib:
                has_abs = "abstract" in bib.lower()
                print("✓ BibTeX" + (" + abstract" if has_abs else ""))
                f_out.write(bib + "\n\n")
                f_out.flush()
            else:
                print("✗ BibTeX failed")
            time.sleep(cfg.REQUEST_DELAY)


def _discover_and_fetch_l2_in() -> None:
    """
    Fetch ALL papers ever citing core papers via OpenAlex, then fetch their
    BibTeX and append to LEVEL2_IN_BIB (resumable: skips already-saved).
    Falls back to an OpenAlex-metadata stub if CrossRef has no BibTeX.
    """
    core_dois = bib_utils.load_dois(cfg.CORE_BIB)
    core_set  = set(core_dois)
    already   = set(bib_utils.load_dois(cfg.LEVEL2_IN_BIB))
    state     = monitor.load_state(cfg.STATE_FILE)

    print(f"\nFetching all papers citing {len(core_dois)} core papers via OpenAlex…")
    all_citing = monitor.fetch_all_citing(
        core_dois, state,
        email=cfg.OPENALEX_EMAIL,
        delay=cfg.REQUEST_DELAY,
    )
    monitor.save_state(cfg.STATE_FILE, state)

    # Deduplicate, exclude core papers and already-saved ones
    unique = []
    seen_d: set[str] = set(already)
    for p in all_citing:
        d = p.get("doi", "").strip().lower()
        if d and d not in core_set and d not in seen_d:
            seen_d.add(d)
            unique.append(p)

    print(f"\nFetching BibTeX for {len(unique)} unique citing papers "
          f"({len(already)} already saved)…\n")

    with open(cfg.LEVEL2_IN_BIB, "a", encoding="utf-8") as f_out:
        for i, p in enumerate(unique, 1):
            doi = p.get("doi", "")
            if not doi:
                continue
            print(f"  [{i:>4}/{len(unique)}] {doi}", end="  ")
            bib = _fetch_bib_with_abstract(doi)
            if bib:
                has_abs = "abstract" in bib.lower()
                print("✓ BibTeX" + (" + abstract" if has_abs else ""))
                f_out.write(bib + "\n\n")
                f_out.flush()
            else:
                stub = _openalex_stub(p)
                if stub:
                    print("✓ stub (CrossRef miss)")
                    f_out.write(stub + "\n\n")
                    f_out.flush()
                else:
                    print("✗ skipped (no DOI)")
            time.sleep(cfg.REQUEST_DELAY)


def _build_full_graph() -> nx.DiGraph:
    """Build graph from the three .bib files, wire all edges, save + summarise."""
    print("\nBuilding graph nodes from .bib files…")
    G = graph_builder.build_graph_from_bibs(
        cfg.CORE_BIB, cfg.LEVEL2_OUT_BIB, cfg.LEVEL2_IN_BIB,
    )
    print(f"  {G.number_of_nodes()} nodes loaded.")
    print("\nWiring citation edges via CrossRef (all nodes)…\n")
    G = graph_builder.wire_edges(
        G, email=cfg.CROSSREF_EMAIL,
        delay=cfg.REQUEST_DELAY, timeout=cfg.TIMEOUT,
    )
    _save_graph(G)
    graph_builder.print_summary(G)
    return G


# ── Interactive review ────────────────────────────────────────────────────────

def _review_papers(new_papers: list[dict]) -> tuple[list[dict], list[dict]]:
    """
    Display new citing papers and ask the user to categorise each one.
    Returns (to_add_to_core, to_add_to_l2_in_only).
    """
    if not new_papers:
        return [], []

    print(f"\n{'='*70}")
    print(f"  REVIEW — {len(new_papers)} new citing paper(s)")
    print(f"  [a] Add to core  [l] Add to L2-In only  [s] Skip")
    print(f"{'='*70}")

    to_core:  list[dict] = []
    to_l2_in: list[dict] = []

    for i, p in enumerate(new_papers, 1):
        print(f"\n[{i}/{len(new_papers)}] {p['title']}")
        print(f"  Authors : {p['authors']}")
        print(f"  Venue   : {p['venue']}  |  {p['date']}")
        print(f"  DOI     : {p['doi'] or p['url']}")
        print(f"  ↳ cites : {p['cited_doi']}")

        while True:
            choice = input("  > ").strip().lower()
            if choice in ("a", "l", "s", ""):
                break
            print("  Enter a, l, or s (or press Enter to skip).")

        if choice == "a":
            to_core.append(p)
            print("    → Queued for core.")
        elif choice == "l":
            to_l2_in.append(p)
            print("    → Queued for L2-In.")
        else:
            print("    → Skipped.")

    return to_core, to_l2_in


# ── Subcommand handlers ───────────────────────────────────────────────────────

def cmd_build(args) -> None:
    """Full build from scratch (Step 1–4)."""
    _ensure_data()
    if not cfg.CORE_BIB.exists():
        print(f"❌  '{cfg.CORE_BIB}' not found. "
              "Copy your references.bib into the data/ directory first.")
        sys.exit(1)

    core_dois = bib_utils.load_dois(cfg.CORE_BIB)
    print(f"✓  {len(core_dois)} core DOIs loaded from '{cfg.CORE_BIB}'.")

    print("\n── STEP 1 of 4: Build L2-Out (papers cited by core) ─────────────────")
    _discover_and_fetch_l2_out(core_dois)

    print("\n── STEP 2 of 4: Build L2-In (papers citing core) ────────────────────")
    _discover_and_fetch_l2_in()

    print("\n── STEP 3 of 4: Wire citation graph ──────────────────────────────────")
    G = _build_full_graph()

    print("\n── STEP 4 of 4: Graph metrics ────────────────────────────────────────")
    _compute_and_save_metrics(G)

    print("\n✅  Build complete.")


def cmd_update(args) -> None:
    """
    Incremental update: check for new citing papers, review them, and
    extend the graph without re-querying all existing nodes.
    """
    _ensure_data()
    if not cfg.CORE_BIB.exists():
        print(f"❌  '{cfg.CORE_BIB}' not found.")
        sys.exit(1)

    core_dois = bib_utils.load_dois(cfg.CORE_BIB)
    state     = monitor.load_state(cfg.STATE_FILE)
    days      = args.days or cfg.DAYS_LOOKBACK

    print(f"Checking for new citations (last {days} days) "
          f"across {len(core_dois)} core papers…\n")

    new_papers = monitor.check_new_citations(
        core_dois, state,
        email=cfg.OPENALEX_EMAIL,
        days_lookback=days,
        delay=cfg.REQUEST_DELAY,
    )
    monitor.save_state(cfg.STATE_FILE, state)

    if not new_papers:
        print("\n✅  No new citations found.")
        return

    monitor.write_report(new_papers, cfg.REPORT_FILE)

    if not args.no_review:
        to_core, to_l2_in = _review_papers(new_papers)
    else:
        to_core  = []
        to_l2_in = new_papers   # auto-add all to L2-In

    # ── Write new L2-In papers ────────────────────────────────────────────────
    all_new_for_l2_in = to_core + to_l2_in   # core papers are also L2-In (citing)
    already_l2_in = set(bib_utils.load_dois(cfg.LEVEL2_IN_BIB))
    l2_in_to_write = [p for p in all_new_for_l2_in
                      if p.get("doi") and p["doi"] not in already_l2_in]

    new_l2_in_dois: list[str] = []
    if l2_in_to_write:
        print(f"\nFetching BibTeX for {len(l2_in_to_write)} new L2-In papers…")
        entries = []
        for p in l2_in_to_write:
            doi = p["doi"]
            bib = _fetch_bib_with_abstract(doi) or _openalex_stub(p)
            entries.append(bib)
            new_l2_in_dois.append(doi)
            time.sleep(cfg.REQUEST_DELAY)
        written = _append_bib(cfg.LEVEL2_IN_BIB, entries)
        print(f"  → {written} entry/entries added to '{cfg.LEVEL2_IN_BIB}'.")

    # ── Write new core papers ─────────────────────────────────────────────────
    already_core = set(bib_utils.load_dois(cfg.CORE_BIB))
    new_core_dois_to_write = [p for p in to_core
                              if p.get("doi") and p["doi"] not in already_core]
    if new_core_dois_to_write:
        print(f"\nFetching BibTeX for {len(new_core_dois_to_write)} new core papers…")
        entries = []
        for p in new_core_dois_to_write:
            bib = _fetch_bib_with_abstract(p["doi"])
            entries.append(bib)
            time.sleep(cfg.REQUEST_DELAY)
        written = _append_bib(cfg.CORE_BIB, entries)
        print(f"  → {written} entry/entries added to '{cfg.CORE_BIB}'.")
        print("\n  ℹ  New core papers added. Discovering their L2-Out references…")
        _discover_and_fetch_l2_out([p["doi"] for p in new_core_dois_to_write])
        print("\n  ℹ  Run 'python main.py graph' for a full edge-wiring rebuild,")
        print("     or continue — an incremental graph update follows now.")

    # ── Incremental graph update ──────────────────────────────────────────────
    if args.no_rebuild:
        print("\n(Skipping graph update. Run 'python main.py graph' when ready.)")
        return

    if not new_l2_in_dois and not new_core_dois_to_write:
        print("\n(No new BibTeX entries written; graph unchanged.)")
        return

    G = _load_graph_or_none()
    if G is None:
        print("\nNo existing graph found — building from scratch…")
        G = _build_full_graph()
    else:
        # Add new nodes from updated bib files
        new_records_l2_in = {
            d: {"doi": d, "level": 3,
                "title": "", "year": "", "journal": ""}
            for d in new_l2_in_dois if d not in G
        }
        new_core_dois = [p["doi"] for p in new_core_dois_to_write if p["doi"] not in G]
        new_records_core = {
            d: {"doi": d, "level": 1,
                "title": "", "year": "", "journal": ""}
            for d in new_core_dois
        }
        for nd, meta in {**new_records_l2_in, **new_records_core}.items():
            G.add_node(nd, **meta)

        # Reload metadata for new nodes from bib files (title/year/journal)
        fresh = graph_builder.build_graph_from_bibs(
            cfg.CORE_BIB, cfg.LEVEL2_OUT_BIB, cfg.LEVEL2_IN_BIB,
        )
        for nd in list(new_records_l2_in) + new_core_dois:
            if nd in fresh:
                G.nodes[nd].update(fresh.nodes[nd])

        # Wire edges only for the newly added nodes
        new_nodes = list(new_records_l2_in) + new_core_dois
        if new_nodes:
            print(f"\nWiring edges for {len(new_nodes)} new node(s)…")
            G = graph_builder.wire_edges(
                G, nodes=new_nodes,
                email=cfg.CROSSREF_EMAIL,
                delay=cfg.REQUEST_DELAY, timeout=cfg.TIMEOUT,
            )
        _save_graph(G)
        graph_builder.print_summary(G)

    _compute_and_save_metrics(G)
    print("\n✅  Update complete.")


def cmd_graph(args) -> None:
    """Full graph rebuild + metrics from existing .bib files."""
    _ensure_data()
    G = _build_full_graph()
    _compute_and_save_metrics(G)
    print("\n✅  Graph rebuilt.")


def cmd_metrics(args) -> None:
    """Compute and display metrics for the existing graph file."""
    if not cfg.GRAPH_FILE.exists():
        print(f"❌  No graph found at '{cfg.GRAPH_FILE}'. Run 'build' or 'graph' first.")
        sys.exit(1)
    G = _load_graph_or_none()
    _compute_and_save_metrics(G, top_n=args.top)


# ── CLI ───────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        prog="lit-network",
        description="Citation-network builder and monitor for systematic literature review.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # build
    sub.add_parser(
        "build",
        help="Full build from references.bib. Discovers L2-Out + L2-In, wires graph, "
             "computes metrics. Safe to re-run; already-fetched BibTeX is skipped.",
    )

    # update
    p_upd = sub.add_parser(
        "update",
        help="Check for new papers citing core (via OpenAlex); review and add to network.",
    )
    p_upd.add_argument(
        "--days", type=int, default=None,
        help=f"Days to look back (default: config.DAYS_LOOKBACK = {cfg.DAYS_LOOKBACK}).",
    )
    p_upd.add_argument(
        "--no-review", action="store_true",
        help="Skip interactive review; add all new papers to L2-In automatically.",
    )
    p_upd.add_argument(
        "--no-rebuild", action="store_true",
        help="Skip graph rebuild after adding papers (do it manually later).",
    )

    # graph
    sub.add_parser(
        "graph",
        help="Rebuild the full citation graph from existing .bib files and recompute metrics. "
             "Requires CrossRef for edge wiring — may take a while for large sets.",
    )

    # metrics
    p_met = sub.add_parser(
        "metrics",
        help="Compute and display graph metrics for the existing GraphML file.",
    )
    p_met.add_argument(
        "--top", type=int, default=10,
        help="Number of top papers to show per metric (default: 10).",
    )

    args = parser.parse_args()
    dispatch = {
        "build":   cmd_build,
        "update":  cmd_update,
        "graph":   cmd_graph,
        "metrics": cmd_metrics,
    }
    dispatch[args.command](args)


if __name__ == "__main__":
    main()
