# LitNetwork

**Map the literature around the papers you care about.**

You give LitNetwork a list of key papers (your *core* papers). It finds what they cite and what cites them, links everything into a citation network, ranks the papers by how central they are, and lets you explore the result in your browser. Come back every few weeks and it shows only the *new* papers that cite your core set, so you can keep a literature review current without re-searching.

It runs entirely on your own computer. Your files stay in a folder you control.

![LitNetwork viewer](docs/screenshot.png)

---

## How it works

Your papers form the center of the network. LitNetwork adds two layers around them:

| Layer | Name in the viewer | Meaning | Source | Ring colour |
|---|---|---|---|---|
| Core | **Core** | Your own curated papers | your `references.bib` | gold |
| Cited by core | **L2-Out** | What your papers build on | CrossRef | blue |
| Cites core | **L2-In** | What has followed from your papers | OpenAlex | green |

Edges point from the citing paper to the cited paper.

## What you need

- Python 3.10 or newer
- An internet connection (LitNetwork queries the free [CrossRef](https://www.crossref.org/) and [OpenAlex](https://openalex.org/) services)
- A BibTeX file (`.bib`) of your core papers, where every entry has a `doi` field. Zotero, Mendeley and Paperpile can export one.

## Install

```bash
git clone <this repository>      # or unzip the download
cd lit-network

python -m venv .venv             # optional but recommended
source .venv/bin/activate        # Windows: .venv\Scripts\activate

pip install -r requirements.txt
```

Open `config.py` and fill in two things:

- **Your email** in `CROSSREF_EMAIL` and `OPENALEX_EMAIL`. This is not a login; it puts you in both services' faster "polite" queue.
- **A free OpenAlex API key** in `OPENALEX_API_KEY` (or set the `OPENALEX_API_KEY` environment variable). Without a key the daily allowance is tiny and finding citing papers fails part-way. Create a free account at <https://openalex.org> and copy the key from <https://openalex.org/settings/api>.

## First run

1. **Add your core papers** to `data/references.bib`. (The example file there is a starting point you can replace.)
2. **Build the network:**

   ```bash
   python main.py build
   ```

   Every paper has to be looked up once, so the first build takes a while ([TODO: rough estimate, e.g. "about X minutes per 100 core papers"]). If it is interrupted (lost connection, closed laptop), run the same command again: it picks up where it stopped and retries only what failed.
3. **Open the viewer:**

   ```bash
   python server.py
   ```

   Your browser opens at <http://127.0.0.1:8000>.

**Adding more core papers later:** add them to `references.bib` and run `python main.py build` again. Only what is new for those papers is fetched.

## Using the viewer

The window has a control panel on the left, the network in the middle, a ranked list of your core papers, and an inspector on the right. Drag the edges between columns to resize them.

### Start small, then grow

Only your core papers are shown at first, so even a network of thousands of papers opens quickly. To see more:

- **Switch on a layer** (L2-Out or L2-In). This loads that layer's top papers by PageRank.
- **Expand Network** adds more papers from a layer, highest PageRank first.
- **Double-click any paper** to load its neighbours.

### Find what matters

Colour and size nodes by year or by a network measure. PageRank is a good first choice. The core list next to the graph ranks your papers by the same measure.

| Measure | What it tells you |
|---|---|
| `in_degree` | Cited a lot within your set: foundational papers |
| `out_degree` / `hub_score` | Cite a lot within your set: reviews and broad methods papers |
| `pagerank` | Overall influence; the best single ranking signal |
| `betweenness` | Bridges between sub-communities |

More measures (authority score, closeness, k-core) are described in [`DEVLOG.md`](DEVLOG.md#graph-metrics). All values are saved to `data/graph_metrics.csv`.

### Inspect a paper

Click a node for its title, authors, journal, abstract, DOI link, metrics and neighbours. Hovering fades everything except its connections; click to pin that focus, and click empty space (or press Esc) to leave it.

### Choose a layout

*Force* (the default) groups connected papers. *Timeline* puts years left to right. *Isomap*, *MDS* and *Spectral* place papers by how many references and citing papers they share, which spreads out crowded graphs and works even when papers aren't directly linked on screen.

### Grow your core list

Select any paper from the other layers, press **Add to cart**, and when you are happy with the cart, press **Promote all to core**. Promotion appends the papers to your `references.bib`, fetches their BibTeX and reference lists, and updates the graph and metrics once.

**Add a paper you already know:** type or paste a DOI in the box at the top of the inspector. The paper's details appear for you to check, you can add it to the cart, and it joins your core list on promotion. Nothing is written until you promote.

### Stay current

Press **Check New Citations**. It looks for papers that cite any of your core papers and were published within a window of days. By default the window runs from your newest core paper (the date is read from the `year` and `month` fields in `references.bib`) to today. A longer window is harmless, because papers you have already seen are skipped. You can override it with the days field in the viewer or `python main.py update --days 30`.

Each new paper is listed once, even if it cites several of your core papers (the card says how many). Triage each one: send it to **core**, keep it as **L2-In**, or **skip** it. Skipped papers are not offered again. **Apply Triage** writes your decisions and updates the graph.

## Other features

- **Several projects:** keep one folder per literature review (`python main.py build --data-dir ~/reviews/my-topic`, or the 📁 button in the viewer).
- **Search and filters:** by title, author, year or DOI, plus year range and minimum connections. A setting controls how many papers get labels.
- **Export** BibTeX, the metrics table (CSV) or the graph (GraphML, for Gephi and similar tools).
- **Command line:** `python main.py status` shows what is built or pending, `python main.py update` runs the citation check in the terminal, and `python main.py metrics --top 15` prints the highest-ranked papers.

## Where your files go

Everything lives in the project folder (`data/` by default). The files you will use most:

- `references.bib`: your core papers. **Back this folder up**: promotion and triage append to this file.
- `graph_metrics.csv`: papers ranked by every measure
- `new_citations.md`: the report from the latest update run

The graph, the L2-Out and L2-In BibTeX files and small cache and state files are also kept there.

## Troubleshooting

| Problem | What to try |
|---|---|
| `ModuleNotFoundError` when building | Run `pip install -r requirements.txt` inside your virtual environment. |
| "OpenAlex pagination error", HTTP 429/403 or "daily budget used up" | Add your free OpenAlex API key (see Install). If the daily budget is used up, it refills at midnight UTC; re-run the same command later. |
| The build stopped on a network error | Run `python main.py build` again. Add `--retry-missing` to retry papers that had no BibTeX. |
| The viewer says there is no graph | Run `python main.py build`, or press **Run full build** in the viewer. |
| A paper is missing from the graph | Check that its entry in `references.bib` has a correct `doi` field. |
| The page loads but the graph is blank | The viewer fetches its drawing libraries from the internet; check your connection. |

## Known limitations

- The core-only view can look scattered if your papers share few direct links. Try a similarity layout (Isomap, MDS, Spectral) or switch on a layer.
- A preprint and its journal version have different DOIs and are treated as separate papers.
- A paper added by DOI can't be promoted if doi.org has no BibTeX record for it.
- The Timeline layout has no year labels, and the similarity layouts are recomputed when you expand the graph, so papers can move.

## Privacy

The viewer is meant for your own computer and has no password, so don't expose it to a network. The only outside services contacted are CrossRef, OpenAlex and doi.org, which receive DOIs and your optional contact email.

## Acknowledgements

The example papers in `references.bib` are mostly drawn from the list of layer-fMRI papers curated by **Renzo Huber** at <https://layerfmri.com/2018/01/04/papers/>. Many thanks to him for maintaining that resource and for making it public.

Citation data come from [CrossRef](https://www.crossref.org/) and [OpenAlex](https://openalex.org/), and the network view is drawn with [Cytoscape.js](https://js.cytoscape.org/).

## For developers

Implementation notes, the full metrics list, the JSON API and internals are in [`DEVLOG.md`](DEVLOG.md).