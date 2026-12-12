# NSE Pine Data

Ready-to-use **TradingView Pine Script v6** indicators for NSE India equities — circuit price bands, mutual-fund scheme counts, and quarterly fund ownership — plus an **All-in-One** bundle combining all three in a single script. Generated automatically from free public NSE data and kept up to date by GitHub Actions.

[![CI](https://github.com/b4b6u/nse-pine-data/actions/workflows/ci.yml/badge.svg)](https://github.com/b4b6u/nse-pine-data/actions/workflows/ci.yml)
[![Update Circuits](https://github.com/b4b6u/nse-pine-data/actions/workflows/update-circuits.yml/badge.svg)](https://github.com/b4b6u/nse-pine-data/actions/workflows/update-circuits.yml)
[![Update MF Count](https://github.com/b4b6u/nse-pine-data/actions/workflows/update-mf-count.yml/badge.svg)](https://github.com/b4b6u/nse-pine-data/actions/workflows/update-mf-count.yml)
[![Update Ownership](https://github.com/b4b6u/nse-pine-data/actions/workflows/update-ownership.yml/badge.svg)](https://github.com/b4b6u/nse-pine-data/actions/workflows/update-ownership.yml)

## Indicators & one-click copy links

| Indicator | Data source | Update cadence | Coverage | Pine Script v6 |
| --- | --- | --- | --- | --- |
| **NSE Circuit Limits** ([view](https://github.com/b4b6u/nse-pine-data/blob/main/output/nse_circuit_limit.pine)) | NSE `sec_list.csv` | Daily (weekdays) | 3,648 symbols — 2% (34), 5% (540), 10% (209), 20% (2,299), No Band (566) | [Raw](https://raw.githubusercontent.com/b4b6u/nse-pine-data/main/output/nse_circuit_limit.pine) |
| **NSE MF Scheme Count** ([view](https://github.com/b4b6u/nse-pine-data/blob/main/output/nse_mf_count.pine)) | Rupeevest aggregation of monthly SEBI mutual-fund portfolio disclosures | Monthly | 1,358 held symbols + 2,295 valid NSE equities held by no scheme; rolling history up to 10 months embedded | [Raw](https://raw.githubusercontent.com/b4b6u/nse-pine-data/main/output/nse_mf_count.pine) |
| **NSE Fund Ownership** ([view](https://github.com/b4b6u/nse-pine-data/blob/main/output/nse_fund_ownership.pine)) | NSE quarterly shareholding-pattern (SHP) XBRL filings | Quarterly | 2,366 symbols (latest quarter: 30-Sep-2026) | [Raw](https://raw.githubusercontent.com/b4b6u/nse-pine-data/main/output/nse_fund_ownership.pine) |
| **NSE All-in-One** ([view](https://github.com/b4b6u/nse-pine-data/blob/main/output/nse_all_in_one.pine)) | All three sources above, bundled offline from the local caches | Whenever any source updates | Circuits 3,648 symbols · MF 1,358 held (+ rolling history) · Ownership 2,366 symbols — one script, toggleable modules | [Raw](https://raw.githubusercontent.com/b4b6u/nse-pine-data/main/output/nse_all_in_one.pine) |

## Quick start — add to TradingView (no setup required)

1. Open any indicator file in [`output/`](output/) — or click its **Raw** link above.
2. Click **Copy raw file** (or select all and copy).
3. Open TradingView → **Pine Editor** → paste the code → click **Save**.
4. Click **Add to chart** on any NSE equity chart.

The scripts update automatically (see below). To pick up a newer version, simply
re-copy the raw file and replace the code in your saved script — or **Watch**
this repository to be notified of changes.

## Indicator details & settings

### NSE Circuit Limits

Shows the daily static price band for the chart symbol in a compact 3-row table
(`Symbol | Circuit Band | Updated (IST)`, with the band cell colour-coded):

| Input | Default | Meaning |
| --- | --- | --- |
| Show header banner | off | Merged `NSE CIRCUIT LIMIT` title row |
| Show band breakdown counts | off | Symbol count per band (2% / 5% / 10% / 20% / No Band) |
| Band colours (×5) | red / orange / yellow / green / grey | Highlight colour per band |
| Table position / Text size | Bottom right / Small | All 9 TradingView positions; Tiny–Large |

### NSE MF Scheme Count

Shows how many mutual-fund schemes hold the chart symbol, month by month, from a
rolling ledger (`data/mf_history.json`, up to 12 months stored, up to 10 embedded):

| Input | Default | Meaning |
| --- | --- | --- |
| Months to show | 4 | 4 / 6 / 8 / 10 — shows up to that many recent months available in the rolling history |
| Table layout | Horizontal | Months left→right in one row, or Vertical (two columns, newest first) |
| Show 0 for NSE stocks with no MF holdings | on | A valid NSE equity held by no scheme shows a real `0`; unknown/non-NSE tickers show `n/a` |
| Color counts by trend | on | Green if the count rose vs the previous month, red if it fell |
| Show header banner | off | Optional title row (no blank gap when off) |

### NSE All-in-One (Circuits + MF Count + Ownership)

All three indicators above in one self-contained script. Each module can be toggled
on/off, and there are two display modes:

- **Separate Tables** (default): Circuit Limit at `Top Right`, MF Scheme Count
  at `Bottom Right`, Fund Ownership at `Bottom Left` — each position fully
  adjustable (all 9 TradingView corners). If two modules share a corner they
  stack cleanly into one panel (Circuit → MF → Ownership, with MF switching to
  its Vertical layout automatically).
- **Unified Panel**: all enabled modules combined into a single stacked panel
  at the chosen position, with MF counts always in Vertical layout.

Shared panel/text/border colours and text size apply across modules; band
colours, MF trend colours and ownership tints keep their own inputs. MF
months (4/6/8/10), Horizontal/Vertical layout (Separate mode), trend colours,
"show 0 for unheld NSE stocks" (membership derived from the embedded circuit
universe), circuit breakdown counts and header banners all work as in the
standalone scripts.

### NSE Fund Ownership

Shows the latest quarterly shareholding breakdown for the chart symbol:
**Promoter %**, **FII/FPI %**, **DII/MF %**, **Public %** and residual
*Other public %*, plus the filing quarter and last-updated stamp.

| Input | Default | Meaning |
| --- | --- | --- |
| Table position | Bottom right | All 9 TradingView positions |
| Text size | Small | Tiny–Large |
| Panel / header / text colours | dark blue-grey theme | Fully customisable |
| Positive / neutral tints | teal / amber | Promoter-cell and accent colours |
| Symbol override | *(chart symbol)* | Force a different NSE symbol |

## Automated cloud updates & quality guards

GitHub Actions regenerates and commits the Pine outputs on a schedule. Every
updater validates its output with `scripts/validate_outputs.py` **before**
committing, so a blocked or truncated scrape can never overwrite a good file:
files must start with `//@version=6`, stay under 150,000 characters, keep every
string literal ≤ 2,500 characters, contain zero `const` declarations, and meet
minimum symbol-coverage floors (circuits ≥ 3,000; ownership and MF ≥ 1,000;
the All-in-One bundle must additionally clear all three dataset floors).
Every updater also rebuilds the All-in-One bundle offline
(`scripts/gen_combined.py`, zero network) from the local caches
(`data/circuits_cache.json`, `data/mf_history.json`, `data/shp_cache.json`)
and validates it with `--target combined` before committing.
Valid ledger progress (`data/*.json`) is preserved even if a fetch partially
fails.

| Workflow | Schedule | Purpose |
| --- | --- | --- |
| `ci.yml` | on push / pull request | Installs dependencies, runs the full test suite and the output validation gate |
| `update-circuits.yml` | 19:00 IST Mon–Fri (13:30 UTC) | Downloads NSE `sec_list.csv`, regenerates the circuit-limit script + All-in-One bundle |
| `update-mf-count.yml` | 06:00 IST on the 12th, 16th & 20th (00:30 UTC) | Refreshes the 12-month MF rolling ledger and script + All-in-One bundle; supports manual `workers`, `limit`, `backfill_min_months` and cache-only runs from the Actions tab |
| `update-ownership.yml` | 19:30 IST on the 22nd & 29th of Jan/Apr/Jul/Oct (14:00 UTC) | Refreshes the quarterly shareholding cache and script + All-in-One bundle after SEBI's filing deadline |

If a data source ever rate-limits cloud runner IPs, forks can simply run any
workflow manually via the **Actions** tab (`workflow_dispatch`), where IP
addresses rotate between runs.

## Forking & running locally

Generic, cross-platform (Python 3.10+; 3.12 used in CI):

```bash
git clone https://github.com/b4b6u/nse-pine-data.git
cd nse-pine-data
python -m venv .venv
# activate the virtual environment (python -m venv docs for your OS)
pip install -r requirements.txt
pip install -r requirements-dev.txt   # tests only

python scripts/gen_circuits.py        # NSE price bands
python scripts/gen_mf_count.py        # MF scheme counts (polite 2-worker fetch)
python scripts/gen_ownership.py       # quarterly shareholding patterns
python scripts/gen_combined.py        # All-in-One bundle (offline, from caches)
python scripts/validate_outputs.py --target all
pytest -q
```

The generators are non-destructive by design: atomic writes, symbol-count
overwrite guards, and incremental caches (`data/mf_history.json`,
`data/shp_cache.json`) that resume where a previous run stopped.

## Repository structure

```
output/                    ready-to-paste Pine Script v6 indicators
data/                      rolling caches (circuits_cache.json, mf_history.json, shp_cache.json)
scripts/                   generators (incl. offline gen_combined.py) + validate_outputs.py gate
tests/                     offline unit tests + live output validation
.github/workflows/         CI + scheduled updater workflows
```

## Disclaimer

For informational and research purposes only — **not investment advice**.
Verify anything you trade against NSE and your broker. Market data is sourced
from publicly available NSE India disclosures and Rupeevest's aggregation of
SEBI mutual-fund portfolio disclosures, which remain subject to their
respective terms.
