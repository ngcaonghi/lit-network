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
  python main.py build [--steps 3-4] [--retry-missing] [--refresh-citing]
  python main.py update [--days N] [--no-review] [--no-rebuild]
  python main.py graph
  python main.py metrics [--top N]
  python main.py status
  python main.py dedupe [--dry-run]
  (add --data-dir PATH to any command to work on another project folder)

Resuming / retrying
-------------------
  Every step is resumable. CrossRef reference lists are cached in
  data/crossref_cache.json and progress/failures are tracked in
  data/build_state.json, so after a crash or a dropped connection just re-run
  `python main.py build`: only the missing pieces are fetched. Use --steps to
  run only some steps (1=L2-Out, 2=L2-In, 3=wire graph, 4=metrics), and
  `python main.py status` to see what is still pending.
"""

import argparse
import importlib.util
import sys
import time
from datetime import date
from pathlib import Path

import networkx as nx

import config as cfg
from lit_network import bib_utils, crossref, openalex, graph_builder, metrics, monitor
from lit_network.cache import BuildState, MessageCache, get_message

if getattr(cfg, "OPENALEX_API_KEY", ""):
    openalex.API_KEY = cfg.OPENALEX_API_KEY


# ── Internal helpers ──────────────────────────────────────────────────────────

# ── Shared state: cache, ledger, dependency check ────────────────────────────

_CACHE: MessageCache | None = None
_STATE: BuildState | None = None


def _cache() -> MessageCache:
    global _CACHE
    if _CACHE is None:
        _CACHE = MessageCache(cfg.CACHE_FILE)
    return _CACHE


def _state() -> BuildState:
    global _STATE
    if _STATE is None:
        _STATE = BuildState(cfg.BUILD_STATE)
    return _STATE


def _workers() -> int:
    """Parallel CrossRef workers; the anonymous pool allows only 1 concurrent request."""
    return cfg.CROSSREF_WORKERS if cfg.CROSSREF_EMAIL else 1


def _check_deps() -> None:
    """Fail fast (before any slow network work) if a required package is missing."""
    missing = [m for m in ("numpy", "scipy") if importlib.util.find_spec(m) is None]
    if missing:
        print(f"❌  Missing package(s): {', '.join(missing)}\n"
              f"    Install with:  pip install -r requirements.txt")
        sys.exit(1)


class _Breaker:
    """Trips after N consecutive network errors so an offline run stops cleanly."""
    def __init__(self, limit: int):
        self.limit, self.count = limit, 0

    def hit(self, status: str) -> bool:
        self.count = self.count + 1 if status == "error" else 0
        return self.count >= self.limit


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


def _checkpoint_graph(G: nx.DiGraph) -> None:
    cfg.GRAPH_FILE.parent.mkdir(parents=True, exist_ok=True)
    nx.write_graphml(G, cfg.GRAPH_FILE)


def _compute_and_save_metrics(G: nx.DiGraph, top_n: int = 10) -> None:
    print("\nComputing graph metrics…")
    m = metrics.compute(G)
    rows = metrics.to_rows(G, m)
    metrics.save_csv(rows, cfg.METRICS_CSV)
    metrics.print_summary(G, m, top_n=top_n)


def _fetch_bib_with_abstract(doi: str) -> tuple[str | None, str]:
    """
    Fetch BibTeX (doi.org) and inject the CrossRef abstract (cached).
    Returns (bibtex, status) with status "ok" | "not_found" | "error".
    """
    bib, status = crossref.fetch_bibtex_ex(doi, email=cfg.CROSSREF_EMAIL,
                                           timeout=cfg.TIMEOUT, max_retries=cfg.MAX_RETRIES)
    if not bib:
        return None, status
    rec, _ = get_message(doi, _cache(), cfg.CROSSREF_EMAIL, cfg.TIMEOUT, cfg.MAX_RETRIES)
    if rec and rec.get("abstract"):
        bib = bib_utils.inject_field(bib, "abstract", rec["abstract"])
    return bib, "ok"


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
    Discover papers cited by `source_dois` (CrossRef reference lists, cached),
    then fetch BibTeX + abstract and append to LEVEL2_OUT_BIB.
    Resumable: cached lists and already-saved entries are skipped, permanent
    BibTeX misses are remembered, transient failures are retried next run.
    """
    cache, state = _cache(), _state()
    core_set = set(bib_utils.load_dois(cfg.CORE_BIB))
    already  = set(bib_utils.load_dois(cfg.LEVEL2_OUT_BIB))
    missing  = set(state["bibtex_missing"])
    l2_seen  = set(already)
    to_fetch: list[str] = []
    ref_errors = 0

    print("Discovering cited DOIs via CrossRef (cached lists are reused)…")
    breaker = _Breaker(cfg.MAX_CONSECUTIVE_ERRORS)
    try:
        for i, doi in enumerate(source_dois, 1):
            was_cached = cache.get(doi) is not None
            rec, status = get_message(doi, cache, cfg.CROSSREF_EMAIL,
                                      cfg.TIMEOUT, cfg.MAX_RETRIES)
            refs = rec["refs"] if rec else []
            if status == "error":
                ref_errors += 1
            new = [r for r in refs if r not in core_set and r not in l2_seen]
            for r in new:
                l2_seen.add(r)
                to_fetch.append(r)
            tag = "cached" if was_cached else ("✗ network error" if status == "error" else "fetched")
            print(f"  [{i:>3}/{len(source_dois)}] {doi} → +{len(new)} new ({tag})")
            if not was_cached:
                time.sleep(cfg.REQUEST_DELAY)
            if breaker.hit(status):
                print("\n⚠  Too many consecutive network errors — stopping. "
                      "Progress saved; re-run when you're back online.")
                break

        new_to_fetch = [d for d in to_fetch if d not in already and d not in missing]
        print(f"\nFetching BibTeX for {len(new_to_fetch)} papers "
              f"({len(already)} already in '{cfg.LEVEL2_OUT_BIB}', "
              f"{len(missing & set(to_fetch))} known to have no BibTeX)…\n")

        breaker = _Breaker(cfg.MAX_CONSECUTIVE_ERRORS)
        with open(cfg.LEVEL2_OUT_BIB, "a", encoding="utf-8") as f_out:
            for i, doi in enumerate(new_to_fetch, 1):
                print(f"  [{i:>4}/{len(new_to_fetch)}] {doi}", end="  ")
                bib, status = _fetch_bib_with_abstract(doi)
                if bib:
                    print("✓ BibTeX" + (" + abstract" if "abstract" in bib.lower() else ""))
                    f_out.write(bib + "\n\n")
                    f_out.flush()
                    state.discard("bibtex_error", doi)
                elif status == "not_found":
                    print("✗ no BibTeX available (won't retry)")
                    state.add("bibtex_missing", doi)
                else:
                    print("✗ network error (will retry next run)")
                    state.add("bibtex_error", doi)
                if breaker.hit(status):
                    print("\n⚠  Too many consecutive network errors — stopping. "
                          "Progress saved; re-run when you're back online.")
                    break
                time.sleep(cfg.REQUEST_DELAY)
    finally:
        cache.flush()
        state.save()


def _discover_and_fetch_l2_in(refresh: bool = False) -> None:
    """
    Fetch all papers citing the core papers via OpenAlex and append their
    BibTeX to LEVEL2_IN_BIB.

    Resumable: core DOIs whose citing list was fully fetched *and* whose citing
    papers all got an entry are recorded as done and not re-queried (use
    refresh=True / --refresh-citing to force). On a CrossRef BibTeX miss a
    minimal OpenAlex-metadata stub is written; on a *network error* nothing is
    written and the core DOI is left un-done so the paper is retried next run.
    """
    state = _state()
    core_dois = bib_utils.load_dois(cfg.CORE_BIB)
    core_set  = set(core_dois)
    already   = set(bib_utils.load_dois(cfg.LEVEL2_IN_BIB))
    mon_state = monitor.load_state(cfg.STATE_FILE)
    done      = set() if refresh else set(state["openalex_done"])
    failed_core: list[str] = []

    print(f"\nFetching papers citing {len(core_dois)} core papers via OpenAlex "
          f"({len(done & core_set)} already complete)…")
    all_citing = monitor.fetch_all_citing(
        core_dois, mon_state, email=cfg.OPENALEX_EMAIL, delay=cfg.REQUEST_DELAY,
        skip=done, failed=failed_core,
    )
    monitor.save_state(cfg.STATE_FILE, mon_state)

    unique, seen_d = [], set(already)
    for p in all_citing:
        d = p.get("doi", "").strip().lower()
        if d and d not in core_set and d not in seen_d:
            seen_d.add(d)
            unique.append(p)

    print(f"\nFetching BibTeX for {len(unique)} unique citing papers "
          f"({len(already)} already saved)…\n")

    bad_core: set[str] = set(failed_core)
    breaker = _Breaker(cfg.MAX_CONSECUTIVE_ERRORS)
    tripped_at = None
    try:
        with open(cfg.LEVEL2_IN_BIB, "a", encoding="utf-8") as f_out:
            for i, p in enumerate(unique, 1):
                doi = p.get("doi", "")
                if not doi:
                    continue
                print(f"  [{i:>4}/{len(unique)}] {doi}", end="  ")
                bib, status = _fetch_bib_with_abstract(doi)
                if bib:
                    print("✓ BibTeX" + (" + abstract" if "abstract" in bib.lower() else ""))
                    f_out.write(bib + "\n\n")
                    f_out.flush()
                    state.discard("bibtex_error", doi)
                elif status == "not_found":
                    stub = _openalex_stub(p)
                    if stub:
                        print("✓ stub (CrossRef miss)")
                        f_out.write(stub + "\n\n")
                        f_out.flush()
                    else:
                        print("✗ skipped (no DOI)")
                else:
                    print("✗ network error (will retry next run)")
                    state.add("bibtex_error", doi)
                    bad_core.add(p["cited_doi"])
                if breaker.hit(status):
                    print("\n⚠  Too many consecutive network errors — stopping. "
                          "Progress saved; re-run when you're back online.")
                    tripped_at = i
                    break
                time.sleep(cfg.REQUEST_DELAY)
        if tripped_at is not None:   # papers we never reached must be retried too
            bad_core.update(p["cited_doi"] for p in unique[tripped_at:])
    finally:
        state.set_list("openalex_done", (done | core_set) - bad_core)
        state.set_list("openalex_failed", failed_core)
        state.save()


def _build_full_graph() -> nx.DiGraph:
    """Build graph from the three .bib files, wire edges (cached), save + summarise."""
    cache, state = _cache(), _state()
    print("\nBuilding graph nodes from .bib files…")
    G = graph_builder.build_graph_from_bibs(
        cfg.CORE_BIB, cfg.LEVEL2_OUT_BIB, cfg.LEVEL2_IN_BIB,
    )
    print(f"  {G.number_of_nodes()} nodes loaded.")
    print("\nWiring citation edges via CrossRef (cached lists are reused)…\n")
    failures: list[str] = []
    try:
        G = graph_builder.wire_edges(
            G, email=cfg.CROSSREF_EMAIL, delay=cfg.REQUEST_DELAY, timeout=cfg.TIMEOUT,
            cache=cache, workers=_workers(), max_retries=cfg.MAX_RETRIES,
            max_consecutive_errors=cfg.MAX_CONSECUTIVE_ERRORS,
            checkpoint=_checkpoint_graph, failures=failures,
        )
    finally:
        cache.flush()
    state.set_list("wire_failed", failures)
    state.save()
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
        cites = p.get("cited_dois") or [p["cited_doi"]]
        print(f"  ↳ cites : {', '.join(cites)}")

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

def _parse_steps(spec: str | None) -> set[int]:
    """'3-4' → {3,4}; '1,3' → {1,3}; None → {1,2,3,4}."""
    if not spec:
        return {1, 2, 3, 4}
    out: set[int] = set()
    try:
        for part in spec.split(","):
            part = part.strip()
            if "-" in part:
                lo, hi = part.split("-")
                out.update(range(int(lo), int(hi) + 1))
            elif part:
                out.add(int(part))
    except ValueError:
        out = set()
    if not out or not out <= {1, 2, 3, 4}:
        print(f"❌  Bad --steps '{spec}'. Use numbers 1-4, e.g. '3-4', '2', or '1,3'.")
        sys.exit(2)
    return out


def _run_step(n: int, title: str, fn):
    """Run one build step; on failure/interrupt explain how to resume from it."""
    print(f"\n── STEP {n} of 4: {title} " + "─" * max(3, 56 - len(title)))
    try:
        return fn()
    except KeyboardInterrupt:
        print(f"\n⏸  Interrupted in step {n}. Progress is saved. "
              f"Resume with:  python main.py build --steps {n}-4")
        sys.exit(130)
    except Exception as e:
        print(f"\n❌  Step {n} failed: {type(e).__name__}: {e}\n"
              f"    Earlier steps are saved. Fix the problem, then resume with:\n"
              f"      python main.py build --steps {n}-4")
        sys.exit(1)


def _pending_summary() -> list[str]:
    st = _state()
    lines = []
    if st["wire_failed"]:
        lines.append(f"{len(st['wire_failed'])} reference lists not fetched (network)")
    if st["bibtex_error"]:
        lines.append(f"{len(st['bibtex_error'])} BibTeX entries not fetched (network)")
    if st["openalex_failed"]:
        lines.append(f"{len(st['openalex_failed'])} core papers with incomplete OpenAlex results")
    if st["update_failed"]:
        lines.append(f"{len(st['update_failed'])} core papers with an incomplete update check "
                     "(retried automatically by the next `update`)")
    return lines


def cmd_build(args) -> None:
    """Full build (Steps 1–4). Safe to re-run: only missing work is redone."""
    _ensure_data()
    if not cfg.CORE_BIB.exists():
        print(f"❌  '{cfg.CORE_BIB}' not found. "
              f"Put your core papers' references.bib there first "
              f"(or point to another project with --data-dir).")
        sys.exit(1)
    steps = _parse_steps(args.steps)
    state = _state()
    if args.retry_missing:
        state.d["bibtex_missing"] = []
        state.save()
        print("Cleared the list of permanently-missing BibTeX entries; they will be retried.")

    core_dois = bib_utils.load_dois(cfg.CORE_BIB)
    print(f"✓  {len(core_dois)} core DOIs loaded from '{cfg.CORE_BIB}'. Running steps: "
          f"{', '.join(map(str, sorted(steps)))}")

    if 1 in steps:
        _run_step(1, "Build L2-Out (papers cited by core)",
                  lambda: _discover_and_fetch_l2_out(core_dois))
    if 2 in steps:
        _run_step(2, "Build L2-In (papers citing core)",
                  lambda: _discover_and_fetch_l2_in(refresh=args.refresh_citing))
    G = None
    if 3 in steps:
        G = _run_step(3, "Wire citation graph", _build_full_graph)
    if 4 in steps:
        if G is None:
            G = _load_graph_or_none()
            if G is None:
                print("❌  No graph file yet — run step 3 first "
                      "(python main.py build --steps 3-4).")
                sys.exit(1)
        _run_step(4, "Graph metrics", lambda: _compute_and_save_metrics(G))

    pending = _pending_summary()
    if pending:
        print("\n⚠  Finished, but some network calls failed:")
        for ln in pending:
            print(f"     • {ln}")
        print("   Re-run `python main.py build` once you're online — only these are retried.")
    else:
        print("\n✅  Build complete.")


def cmd_dedupe(args) -> None:
    """Remove repeated DOIs inside each .bib file of the project (backups are kept)."""
    total = 0
    for path in (cfg.CORE_BIB, cfg.LEVEL2_OUT_BIB, cfg.LEVEL2_IN_BIB):
        r = bib_utils.dedupe_bib_file(path, dry_run=args.dry_run)
        if not path.exists():
            continue
        n = len(r["removed"])
        total += n
        verb = "would remove" if args.dry_run else "removed"
        print(f"{path.name}: {r['entries']} entries, {verb} {n} duplicate(s)"
              + (f"  (backup: {path.name}.bak)" if r["written"] else ""))
        for d in r["removed"][:10]:
            print(f"    - {d}")
        if n > 10:
            print(f"    … and {n - 10} more")
    if total and not args.dry_run:
        print("\nRun `python main.py graph` (or Full Rebuild in the viewer) to refresh the graph.")
    elif total:
        print("\nDry run only. Re-run without --dry-run to apply.")
    else:
        print("\n✅  No duplicates found.")


def cmd_status(args) -> None:
    """Show what exists and what is still pending/failed."""
    st, cache = _state(), _cache()
    counts = {n: len(bib_utils.load_dois(p)) if p.exists() else 0
              for n, p in (("core", cfg.CORE_BIB), ("L2-Out", cfg.LEVEL2_OUT_BIB),
                           ("L2-In", cfg.LEVEL2_IN_BIB))}
    all_dois = set()
    for p in (cfg.CORE_BIB, cfg.LEVEL2_OUT_BIB, cfg.LEVEL2_IN_BIB):
        if p.exists():
            all_dois |= set(bib_utils.load_dois(p))
    unwired = [d for d in all_dois if cache.get(d) is None]
    core = set(bib_utils.load_dois(cfg.CORE_BIB)) if cfg.CORE_BIB.exists() else set()
    print("OpenAlex key: " + ("set" if openalex.API_KEY else
          "NOT SET — get a free key at https://openalex.org/settings/api (config.OPENALEX_API_KEY)"))
    print("Papers      : " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    G = _load_graph_or_none() if cfg.GRAPH_FILE.exists() else None
    print(f"Graph file  : {'%d nodes, %d edges' % (G.number_of_nodes(), G.number_of_edges()) if G else 'none yet'}")
    print(f"CrossRef cache: {len(cache)} DOIs cached; {len(unwired)} papers have no reference list yet")
    print(f"OpenAlex    : {len(set(st['openalex_done']) & core)}/{len(core)} core papers fully fetched")
    print(f"BibTeX      : {len(st['bibtex_error'])} failed (network, will retry), "
          f"{len(st['bibtex_missing'])} permanently unavailable")
    for ln in _pending_summary():
        print(f"⚠  {ln}")
    if unwired or st["bibtex_error"] or st["openalex_failed"] or len(set(st['openalex_done']) & core) < len(core):
        print("\n→ Run `python main.py build` to fetch what is missing.")
    else:
        print("\n✓ Nothing pending.")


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
    if args.days:
        days = args.days
    else:
        days, newest = bib_utils.default_lookback_days(cfg.CORE_BIB, cfg.DAYS_LOOKBACK)
        if newest:
            print(f"Default window: {days} days (newest core paper is dated {newest}; "
                  "override with --days N)")
    bs        = _state()

    # Core papers whose previous check failed get a longer window that covers
    # the period they missed.
    pending = {d: s_ for d, s_ in bs["update_failed"].items() if d in core_dois}
    regular = [d for d in core_dois if d not in pending]
    failed_now: dict[str, str] = {}

    print(f"Checking for new citations (last {days} days) "
          f"across {len(core_dois)} core papers…\n")
    new_papers = monitor.check_new_citations(
        regular, state, email=cfg.OPENALEX_EMAIL,
        days_lookback=days, delay=cfg.REQUEST_DELAY, failed=failed_now,
    )
    if pending:
        oldest = min(date.fromisoformat(v) for v in pending.values())
        pdays  = max(days, (date.today() - oldest).days + 1)
        print(f"\nRetrying {len(pending)} core paper(s) that failed last time "
              f"(window: {pdays} days)…\n")
        new_papers += monitor.check_new_citations(
            list(pending), state, email=cfg.OPENALEX_EMAIL,
            days_lookback=pdays, delay=cfg.REQUEST_DELAY, failed=failed_now,
        )
    monitor.save_state(cfg.STATE_FILE, state)
    # One entry per paper, however many core papers it cites; drop what is already known.
    known = set(bib_utils.load_dois(cfg.CORE_BIB)) | set(bib_utils.load_dois(cfg.LEVEL2_IN_BIB))
    new_papers, dstats = monitor.dedupe_papers(new_papers, known=known,
                                               skipped=set(bs.d.get("skipped_dois", [])))
    if monitor.describe_dedupe(dstats):
        print("\n" + monitor.describe_dedupe(dstats))
    bs.d["update_failed"] = {d: min(pending.get(d, v), v) for d, v in failed_now.items()}
    bs.save()
    if failed_now:
        print(f"\n⚠  {len(failed_now)} core paper(s) could not be checked (network). "
              "They will be retried automatically at the next `update`.")

    if not new_papers:
        print("\n✅  No new citations found.")
        return

    monitor.write_report(new_papers, cfg.REPORT_FILE)

    if not args.no_review:
        to_core, to_l2_in = _review_papers(new_papers)
    else:
        to_core  = []
        to_l2_in = new_papers   # auto-add all to L2-In

    chosen = {p["doi"] for p in to_core + to_l2_in}
    rejected = [p["doi"] for p in new_papers if p.get("doi") and p["doi"] not in chosen]
    if rejected:                      # remember rejections so they are not offered again
        bs.d["skipped_dois"] = sorted(set(bs.d.get("skipped_dois", [])) | set(rejected))
        bs.save()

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
            bib, status = _fetch_bib_with_abstract(doi)
            if not bib:
                bib = _openalex_stub(p)
                if status == "error":
                    print(f"  ⚠ network error for {doi}: wrote a minimal entry instead")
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
        entries, ok_core = [], []
        for p in new_core_dois_to_write:
            bib, status = _fetch_bib_with_abstract(p["doi"])
            if bib:
                entries.append(bib)
                ok_core.append(p)
            else:
                print(f"  ✗ no BibTeX for {p['doi']} ({status}); not added to core. "
                      "Try again later.")
            time.sleep(cfg.REQUEST_DELAY)
        new_core_dois_to_write = ok_core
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
            wf: list[str] = []
            try:
                G = graph_builder.wire_edges(
                    G, nodes=new_nodes, email=cfg.CROSSREF_EMAIL,
                    delay=cfg.REQUEST_DELAY, timeout=cfg.TIMEOUT,
                    cache=_cache(), workers=_workers(), max_retries=cfg.MAX_RETRIES,
                    max_consecutive_errors=cfg.MAX_CONSECUTIVE_ERRORS, failures=wf,
                )
            finally:
                _cache().flush()
            bs.set_list("wire_failed", set(bs["wire_failed"]) | set(wf))
            bs.save()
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
    # --data-dir works before or after the subcommand
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--data-dir", default=argparse.SUPPRESS, metavar="PATH",
        help="Project folder holding references.bib and all generated files "
             "(default: ./data, or $LITNET_DATA_DIR).",
    )
    parser.add_argument("--data-dir", default=argparse.SUPPRESS, metavar="PATH",
                        help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)

    # build
    p_bld = sub.add_parser(
        "build", parents=[common],
        help="Full build from references.bib. Discovers L2-Out + L2-In, wires graph, "
             "computes metrics. Safe to re-run: only missing/failed work is redone.",
    )
    p_bld.add_argument(
        "--steps", default=None,
        help="Run only some steps: 1=L2-Out, 2=L2-In, 3=wire graph, 4=metrics. "
             "E.g. --steps 4, --steps 3-4, --steps 1,3. Default: all.",
    )
    p_bld.add_argument(
        "--retry-missing", action="store_true",
        help="Also retry BibTeX entries previously found to be permanently unavailable.",
    )
    p_bld.add_argument(
        "--refresh-citing", action="store_true",
        help="Re-query OpenAlex for ALL core papers (normally only new/failed ones).",
    )

    # update
    p_upd = sub.add_parser(
        "update", parents=[common],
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
        "graph", parents=[common],
        help="Rebuild the full citation graph from existing .bib files and recompute metrics. "
             "Requires CrossRef for edge wiring — may take a while for large sets.",
    )

    # metrics
    p_met = sub.add_parser(
        "metrics", parents=[common],
        help="Compute and display graph metrics for the existing GraphML file.",
    )
    p_met.add_argument(
        "--top", type=int, default=10,
        help="Number of top papers to show per metric (default: 10).",
    )

    p_dd = sub.add_parser(
        "dedupe", parents=[common],
        help="Remove repeated DOIs inside references.bib / level2_*.bib (keeps .bak backups).",
    )
    p_dd.add_argument("--dry-run", action="store_true", help="Only report what would be removed.")

    sub.add_parser("status", parents=[common],
                   help="Show what is built and what is still pending/failed.")

    args = parser.parse_args()
    if getattr(args, "data_dir", None):
        folder = Path(args.data_dir).expanduser().resolve()
        cfg.set_data_dir(folder)
        print(f"📁 Project folder: {folder}")
    if args.command in ("build", "graph", "metrics", "update"):
        _check_deps()
    dispatch = {
        "status":  cmd_status,
        "dedupe":  cmd_dedupe,
        "build":   cmd_build,
        "update":  cmd_update,
        "graph":   cmd_graph,
        "metrics": cmd_metrics,
    }
    dispatch[args.command](args)


if __name__ == "__main__":
    main()
