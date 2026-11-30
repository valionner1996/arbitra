# 🎯 Arbitra

**A local dashboard for spying on Facebook / Meta ads — without a browser, without an account, without editing Python to change a keyword.**

Arbitra talks straight to the **Meta Ad Library GraphQL API** through a bundled client, so a keyword search returns hundreds of ads in seconds instead of minutes. It turns raw ad data into three things arbitrage and dropshipping work actually needs: **which keywords are still uncontested**, **which creatives competitors are scaling**, and **how fast a competitor is growing**.

Everything runs on your own machine at `http://127.0.0.1:8899`. No cloud, no login, no telemetry — your data stays in local JSON files and Excel reports.

---

## ✨ What it does

| Feature | What you get |
|---|---|
| 🔍 **Keyword research** | Paste keywords + country → every running ad for each keyword, with duplicate counts, CTA buttons, launch dates and landing pages. |
| 🟢 **Green Ocean scan** | Scores keywords by competition: zero ads = free lane, 1–4 = low, 5+ = competitive, crowded. Find markets nobody has taken yet. |
| 📊 **Analyse** | Product cards from the ads in a run: most duplicated ad, oldest creative and its age, image/video split per advertiser. |
| 🎯 **Competitor tracker** | Track any page over time: ads running now, change since last check, first launch, newest ad, growth curve. |
| ⬇️ **Creative downloader** | Download every image/video a page is running — or a batch of individual ad links — straight to `downloads/`, ready to reuse for research. |
| 📤 **Excel + CSV export** | Every run is saved as a formatted `.xlsx`, plus CSV export of any filtered view. |

The whole UI is a single-page dashboard: live log while a run works, deep-linkable tabs (`#research`, `#results`, `#green`, `#tracker`, `#history`), sticky table headers, sortable columns, filters by CTA / level / launch date / duplicates.

---

## 📦 Requirements

- **Python 3.9+** (developed on 3.11)
- pip packages: `requests`, `pandas`, `xlsxwriter`, `openpyxl`
- Windows, macOS or Linux — the bundled `.bat` / `.vbs` launchers are Windows-only conveniences; elsewhere you just run `python server.py`

No API key is needed: the Ad Library endpoint used here is the same public one the website calls, so no Meta developer account or app review is involved.

---

## 🚀 Installation

### 1. Clone the repository

```bash
git clone https://github.com/valionner1996/arbitra.git
cd arbitra
```

No git? Download the ZIP from GitHub and unzip it, then `cd` into the folder.

### 2. Create a virtual environment (recommended)

```bash
python -m venv .venv

# Windows
.venv\Scripts\activate

# macOS / Linux
source .venv/bin/activate
```

### 3. Install the dependencies

```bash
pip install -r requirements.txt
pip install -e ./MetaAdsCollector
```

The second command installs the bundled collector library (`MetaAdsCollector/`) in editable mode so `import meta_ads_collector` resolves to this repository's copy rather than a PyPI version.

### 4. Start it

```bash
python server.py
```

The dashboard opens by itself at **http://127.0.0.1:8899**. Changes to `METAAD_PORT` in your environment move it to another port.

---

## 🖱️ Windows quick start (no terminal)

Two launchers are included for double-clicking:

| Launcher | What it does |
|---|---|
| **`run.bat`** | Installs anything missing, keeps a visible console window, starts the server. Close the window or press `Ctrl+C` to stop. |
| **`run_hidden.vbs`** | Starts the server in the background with **no console window** (`pythonw.exe`) and opens the dashboard. Output goes to `data\server.log`. Stop it with **`stop.bat`**. |

Launching either one while the server is already running just re-opens the dashboard instead of failing.

On macOS / Linux, use `python server.py` and stop it with `Ctrl+C`.

---

## 🧭 First run, in 60 seconds

1. Open the **Keyword research** tab, paste one keyword per line, pick a country, set *max ads per keyword*, press ▶ **Run**.
2. Watch the live log — the results table fills while it runs. Press ⏹ **Stop** to keep what was collected so far.
3. Switch to **Results** and sort by **duplicates**: high duplicate counts are the creatives an advertiser is actually scaling.
4. Open **Green Ocean**, press *Load illness keywords* (500 niche terms) and scan — the zero-ad rows are your candidates.
5. In **Competitor tracker**, add a page by Ad Library link, page id or name, then press 🔄 **Update** daily to build a growth curve.

### Useful details

- **Date windows** are sent to Facebook, not applied after download, so far less data is pulled. The *"Only ads launched in the window"* toggle keeps just the ads that actually started inside it; turn it off to also keep older ads that were still running during that period.
- **One job at a time** — research, scan and tracker runs queue behind each other and the buttons disable themselves.
- Competitor snapshots stop at *max ads / competitor* (default 500); the card shows `500+` when that cap is hit.
- Raise the **delay between requests** if Facebook starts refusing requests.

---

## 🗂️ Project layout

| Path | Role |
|---|---|
| `server.py` | Local HTTP backend, REST-ish `/api/*` endpoints, job state, Excel export (start this) |
| `engine.py` | `AdEngine` — pagination, keyword search, green-ocean checks, competitor snapshots, media downloads |
| `store.py` | JSON persistence and Excel report generation |
| `dashboard.html` | The entire single-page dashboard |
| `arbitrage.py` | Original standalone script + the 500-keyword illness list used by Green Ocean (kept intact) |
| `MetaAdsCollector/` | Bundled Python client for the Meta Ad Library API (no browser automation) |
| `run.bat`, `run_hidden.vbs`, `stop.bat` | Windows launchers |
| `data/` | Saved runs, job index, competitor history (created at first start, git-ignored) |
| `reports/` | Generated `.xlsx` reports (git-ignored) |
| `downloads/` | Downloaded creatives (git-ignored) |

---

## ⚙️ How it works (and the one trap)

`engine.paginate()` drives `MetaAdsClient.search_ads()` directly instead of the library's convenience `search()`. That method reuses a single `session_id` / `collation_token` across pages, and Facebook then collapses results and returns an empty page after ~100 ads — a run asking for 1000 ads stopped at 104. Sending a fresh token per request removes the ceiling (same query: 104 → 1000+, all unique) and returns ad variants instead of collapsed groups, which also makes competitor counts match the Ad Library UI.

If you ever call the collector library on your own, keep this in mind.

---

## 🩺 Troubleshooting

| Symptom | Fix |
|---|---|
| `Address already in use` | A server is already running on 8899 — the launchers just open the dashboard. Use `stop.bat` (Windows) or kill the `python server.py` process. |
| `ModuleNotFoundError: meta_ads_collector` | Run `pip install -e ./MetaAdsCollector` from the repo root. |
| `Dynamic doc_id extraction found no matches` | Harmless warning: the collector falls back to hardcoded API ids in `MetaAdsCollector/meta_ads_collector/constants.py`. Refresh those if every request starts failing. |
| Requests start getting refused | Increase the per-run delay, or use one of the proxy options in the collector. |
| Empty results for a past date window | Tick **Include inactive ads** — otherwise only ads from that period that are *still* running are returned. |
| Blurry / missing videos | A stopped or deleted ad can no longer be fetched; the log names the ones that failed and the rest of the batch continues. |

---

## ⚖️ Disclaimer

Arbitra is a research tool for personal, educational use. It reads data that the Ad Library publishes publicly, but automated access may not comply with Meta's Terms of Service — you are responsible for how you use it, for rate-limiting your requests, and for what you do with downloaded creative assets. No warranty of any kind; use at your own risk.

---

## 📄 License

Released under the [MIT License](LICENSE) © 2026 Sofiane Goumrhar. The bundled [MetaAdsCollector](MetaAdsCollector/) library keeps its own MIT license.

Built with Python's standard library (no web framework), a single HTML file, and the bundled [MetaAdsCollector](MetaAdsCollector/).
