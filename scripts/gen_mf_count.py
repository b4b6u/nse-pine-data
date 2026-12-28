#!/usr/bin/env python3
"""Generate ``output/nse_mf_count.pine`` - how many Indian mutual-fund schemes
hold each NSE stock, across a rolling multi-month history.

Data source (free, public, no API key): Rupeevest's stock-holdings JSON API,
which aggregates the SEBI-mandated monthly portfolio disclosures of every Indian
mutual fund.

1. ``GET /mf_stock_portfolio/get_search_data_stock`` returns every tracked stock
   as ``{"compname", "s_name", "fincode", "stock_search"}`` where
   ``stock_search`` is ``"Reliance Industries Ltd. | 500325 | RELIANCE"``; the
   trailing field is the NSE symbol, so no fuzzy name matching is needed.
2. For one stock, ``POST /mf_stock_portfolio/get_stock_detail_new`` with its
   ``fincode`` returns one row per holding scheme plus four month columns
   (``month_name_1`` .. ``month_name_4``).  A scheme counts towards a month when
   its ``month_name_<n>`` value is populated.

Two hard constraints were measured live and shape the design:

* **The CSRF token is bound to the stock whose page minted it.**  A session
  warmed on one stock's page gets an empty ``204`` for every other stock, so one
  warm-up cannot be shared across stocks - each symbol genuinely costs two
  requests (~8.5 s).  ``--workers`` therefore *is* the request rate: three
  parallel workers are still fully served while four and above get throttled, so
  the default is deliberately low.  Every request also jitters 0.35-0.75 s, and
  a throttled fetch cools down 15 s -> 30 s -> 60 s before retrying.
* **Four months is the ceiling.**  ``get_stock_detail_new`` ignores every month
  parameter (``month``, ``period``, ``year``, ...) and the page only renders
  ``mon_1_head`` .. ``mon_4_head``.  Longer history (up to 12 months) therefore
  accumulates in the permanent rolling ledger ``data/mf_history.json``: every run
  merges the months the source returned and never deletes older ones::

      {"months": ["2026-07", ...],                    # oldest -> newest
       "month_labels": {"2026-07": "Jul-26", ...},
       "symbols": {"RELIANCE": {"2026-07": 658, ..., "2026-10": 665}},
       "coverage": {"fetched_fincodes": 1799, "total_fincodes": 1799, ...},
       "updated_ist": "11-Dec-2026 23:55 IST",
       "sec_symbols": ["..."], "unheld": ["SKYWAYS", ...]}

The ledger is flushed atomically every 25 symbols, so an interrupted run resumes
where it stopped, and up to three passes (pausing 60-120 s between them) push
coverage past 98% before ``output/nse_mf_count.pine`` is rewritten.

"0" versus "n/a": a stock that is a valid NSE equity (official ``sec_list.csv``)
but which no scheme holds renders a real ``0`` (e.g. ``SKYWAYS``); any other
ticker stays ``n/a``.  ``showZeroForUnheldNse`` can hide those zeros.

Safety: on HTTP 403 / timeout / garbage payload the script logs a warning and
exits cleanly *without touching* an existing ``output/nse_mf_count.pine``, and it
refuses to overwrite below ``--min-symbols`` resolved stocks.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import symbol_universe  # noqa: E402

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

BASE_URL = "https://www.rupeevest.com"
STOCK_LIST_URL = BASE_URL + "/mf_stock_portfolio/get_search_data_stock"
STOCK_DETAIL_URL = BASE_URL + "/mf_stock_portfolio/get_stock_detail_new"
STOCK_PAGE_URL = BASE_URL + "/Mutual-Fund-Holdings/{fincode}"
HOLDINGS_PAGE = BASE_URL + "/Mutual-Fund-Holdings"

# Official daily NSE equity list - used to recognise valid NSE symbols that no
# mutual fund holds, so they can render a real 0 instead of n/a.
SEC_LIST_URL = "https://nsearchives.nseindia.com/content/equities/sec_list.csv"

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

BLOCKED_STATUS = {401, 403, 405, 419, 429, 500, 502, 503, 504}

IST = timezone(timedelta(hours=5, minutes=30), "IST")

MAX_CHUNK_CHARS = 2500
MAX_PINE_CHARS = 150_000
MIN_SYMBOLS_DEFAULT = 200
MAX_MONTHS_KEPT = 12       # rolling-ledger retention
MAX_MONTHS_EMBEDDED = 10   # months written into the .pine file
DEFAULT_WORKERS = 1        # requests.Session is not thread-safe: see resolve_symbols
JITTER = (0.35, 0.75)      # seconds, per request, per worker
COOLDOWN_STEPS = (15, 30, 60)

# Every request carries an explicit (connect, read) timeout so a tarpitted socket
# can never hang the run: the host accepts the connection and then stalls the
# body, which a single ``timeout=60`` did not bound.
REQUEST_TIMEOUT = (8, 12)
FLUSH_EVERY = 10           # symbols between ledger flushes / progress lines

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = PROJECT_ROOT / "output" / "nse_mf_count.pine"
DEFAULT_HISTORY = PROJECT_ROOT / "data" / "mf_history.json"
LEGACY_CACHE = PROJECT_ROOT / "data" / "mf_count_cache.json"
DEFAULT_RETRY_QUEUE = PROJECT_ROOT / "data" / "failed_symbols.json"

SYMBOL_RE = re.compile(r"^[A-Z0-9&.\-]{1,20}$")
CSRF_RE = re.compile(r"""name=["']csrf-token["']\s+content=["']([^"']+)["']""")
MONTH_KEY_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
MONTH_LABEL_RE = re.compile(r"^([A-Za-z]{3})-(\d{2})$")

MONTH_ABBR = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)


class SourceUnavailable(RuntimeError):
    """The aggregator refused the request (403/timeout/HTML instead of JSON)."""


class FilingGone(RuntimeError):
    """Permanently unavailable (HTTP 404/410): not throttling, never retried."""


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def ist_now() -> datetime:
    return datetime.now(IST)


def stamp(value: datetime) -> str:
    """``11-Dec-2026 23:55 IST``."""
    return value.astimezone(IST).strftime("%d-%b-%Y %H:%M IST")


def month_label(key: str) -> str:
    """``"2026-07"`` -> ``"Jul-26"``."""
    year, month = key.split("-")
    return f"{MONTH_ABBR[int(month) - 1]}-{year[2:]}"


def month_key_sort(key: str) -> Tuple[int, int]:
    year, month = key.split("-")
    return int(year), int(month)


def is_month_key(value: object) -> bool:
    return isinstance(value, str) and bool(MONTH_KEY_RE.match(value))


def label_to_key(label: object) -> str | None:
    """``"Oct-26"`` -> ``"2026-10"`` (``None`` for anything else)."""
    if not isinstance(label, str):
        return None
    match = MONTH_LABEL_RE.match(label.strip())
    if not match:
        return None
    abbr = match.group(1).capitalize()
    if abbr not in MONTH_ABBR:
        return None
    return f"20{match.group(2)}-{MONTH_ABBR.index(abbr) + 1:02d}"


def write_atomic(path: Path, text: str) -> None:
    """Write ``text`` via a temp file in the same directory, then ``os.replace``."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            Path(tmp_name).unlink(missing_ok=True)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------- #
# Session / download
# --------------------------------------------------------------------------- #


def build_session() -> requests.Session:
    """A private session for one worker.

    ``requests.Session`` is **not** thread-safe: sharing one across threads left
    ESTABLISHED sockets that the host never closed.  Every caller therefore gets
    its own session, and the detail POST opts out of keep-alive reuse.
    """
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": BROWSER_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    return session


def fetch_stock_list(
    session: requests.Session,
    timeout: Tuple[int, int] | int = REQUEST_TIMEOUT,
    attempts: int = 4,
) -> List[dict]:
    """Fetch the tracked-stock index (``stock_data_search`` records)."""
    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": HOLDINGS_PAGE,
    }
    last_error = ""
    for attempt in range(1, max(1, attempts) + 1):
        try:
            response = session.get(STOCK_LIST_URL, headers=headers, timeout=timeout)
        except requests.RequestException as exc:
            last_error = f"network error: {exc}"
        else:
            if response.status_code == 200:
                try:
                    payload = response.json()
                except ValueError as exc:
                    last_error = f"invalid JSON: {exc}"
                else:
                    records = payload.get("stock_data_search") if isinstance(payload, dict) else None
                    if isinstance(records, list) and records:
                        return records
                    last_error = "empty stock list payload"
            else:
                last_error = f"HTTP {response.status_code}"
        if attempt < attempts:
            time.sleep(COOLDOWN_STEPS[min(attempt - 1, len(COOLDOWN_STEPS) - 1)])
    raise SourceUnavailable(last_error or "stock index unavailable")


def fetch_detail(
    symbol: str,
    fincode: int,
    timeout: Tuple[int, int] | int = REQUEST_TIMEOUT,
    attempts: int = 4,
    jitter: Tuple[float, float] = JITTER,
) -> dict | None:
    """Fetch one stock's scheme-level detail in a fresh warm-up session.

    Returns the decoded JSON document, or ``None`` when the source holds no
    mutual-fund data for this stock (empty 204).  Raises :class:`FilingGone` for
    permanently missing pages and :class:`SourceUnavailable` once the retry
    budget is spent on throttling/timeouts.  The warm-up is unavoidable: the
    CSRF token only authorises the stock whose page minted it.
    """
    page_url = STOCK_PAGE_URL.format(fincode=fincode)
    last_error = ""
    for attempt in range(1, max(1, attempts) + 1):
        time.sleep(random.uniform(*jitter))
        session = build_session()
        try:
            page = session.get(page_url, timeout=timeout)
            if page.status_code in (404, 410):
                raise FilingGone(f"HTTP {page.status_code}")
            if page.status_code != 200:
                raise SourceUnavailable(f"warm-up HTTP {page.status_code}")

            match = CSRF_RE.search(page.text or "")
            session.headers.update(
                {
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "X-Requested-With": "XMLHttpRequest",
                    "X-CSRF-Token": match.group(1) if match else "",
                    "Origin": BASE_URL,
                    "Referer": page_url,
                    "Sec-Fetch-Dest": "empty",
                    "Sec-Fetch-Mode": "cors",
                    "Sec-Fetch-Site": "same-origin",
                    # The host tarpits reused keep-alive sockets: drop the
                    # connection after the POST so the next stock dials fresh.
                    "Connection": "close",
                }
            )
            time.sleep(random.uniform(*jitter))
            response = session.post(STOCK_DETAIL_URL, data={"fincode": fincode}, timeout=timeout)
        except (FilingGone, SourceUnavailable):
            raise
        except requests.RequestException as exc:
            raise SourceUnavailable(f"{type(exc).__name__}: {exc}") from exc
        finally:
            session.close()

        if response.status_code in (404, 410):
            raise FilingGone(f"HTTP {response.status_code}")
        if response.status_code == 204 or not response.content:
            # A 204 really means "no mutual fund files this stock".
            return None
        if response.status_code != 200:
            last_error = f"detail HTTP {response.status_code}"
        else:
            try:
                payload = response.json()
            except ValueError as exc:
                last_error = f"invalid JSON: {exc}"
            else:
                if isinstance(payload, dict):
                    return payload
                last_error = "unexpected detail payload (not an object)"
        if attempt < attempts:
            cooldown = COOLDOWN_STEPS[min(attempt - 1, len(COOLDOWN_STEPS) - 1)]
            print(f"[mf-count] {symbol}: {last_error}; cooling down {cooldown}s", file=sys.stderr)
            time.sleep(cooldown)
    raise SourceUnavailable(f"{symbol}: {last_error or 'detail fetch failed'}")


def fetch_sec_symbols(timeout: int = 60) -> List[str]:
    """Official NSE equity symbols (``sec_list.csv``) - proves "0 held" stocks."""
    session = build_session()
    session.headers.update({"Accept": "text/csv,text/plain,*/*"})
    try:
        response = session.get(SEC_LIST_URL, timeout=timeout)
    except requests.RequestException as exc:
        raise SourceUnavailable(f"network error: {exc}") from exc
    finally:
        session.close()

    if response.status_code != 200 or not response.content:
        raise SourceUnavailable(f"sec_list.csv HTTP {response.status_code}")
    lines = response.content.decode("utf-8-sig", errors="replace").splitlines()
    if not lines or "SYMBOL" not in lines[0].upper():
        raise SourceUnavailable("unexpected sec_list.csv header")
    symbols = set()
    for line in lines[1:]:
        symbol = line.split(",")[0].strip().upper()
        if SYMBOL_RE.match(symbol):
            symbols.add(symbol)
    if len(symbols) < 500:
        raise SourceUnavailable(f"only {len(symbols)} symbols in sec_list.csv")
    return sorted(symbols)


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


def parse_stock_list(records: Iterable[Mapping]) -> Dict[str, int]:
    """Reduce stock-index records to ``{NSE symbol: fincode}``, sorted by symbol.

    The NSE symbol is the last ``|``-separated field of ``stock_search``
    (``"Reliance Industries Ltd. | 500325 | RELIANCE"``).  First record wins for
    a duplicated symbol.
    """
    entries: Dict[str, int] = {}
    for record in records:
        if not isinstance(record, Mapping):
            continue
        symbol = str(record.get("stock_search") or "").rsplit("|", 1)[-1].strip().upper()
        if not symbol or not SYMBOL_RE.match(symbol) or symbol in entries:
            continue
        try:
            fincode = int(record.get("fincode"))
        except (TypeError, ValueError):
            continue
        entries[symbol] = fincode
    return dict(sorted(entries.items()))


def extract_months(detail: Mapping) -> Dict[str, int]:
    """Map ``{YYYY-MM: scheme_count}`` for the four months in one payload.

    Only columns whose label really is a month (``"Oct-26"``) are used - the
    payload reuses those fields for other numbers when a stock is stale.  Rows
    are de-duplicated by ``schemecode`` so one scheme cannot count twice.
    """
    rows = detail.get("stock_data") if isinstance(detail, Mapping) else None
    if not isinstance(rows, list) or not rows:
        return {}

    unique: Dict[object, Mapping] = {}
    for position, row in enumerate(rows):
        if not isinstance(row, Mapping):
            continue
        key = row.get("schemecode")
        unique.setdefault(key if key is not None else ("row", position), row)

    months: Dict[str, int] = {}
    for index in (1, 2, 3, 4):
        key = label_to_key(detail.get(f"month_name_{index}"))
        if key is None:
            continue
        months[key] = sum(
            1 for row in unique.values() if row.get(f"month_name_{index}") is not None
        )
    return months


# --------------------------------------------------------------------------- #
# Rolling history ledger
# --------------------------------------------------------------------------- #


def load_history(path: Path) -> dict:
    """Load and normalise ``data/mf_history.json``; corrupt input never crashes."""
    try:
        with Path(path).open("r", encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}

    raw_symbols = data.get("symbols")
    symbols: Dict[str, Dict[str, int]] = {}
    for symbol, series in (raw_symbols.items() if isinstance(raw_symbols, dict) else ()):
        if not isinstance(symbol, str) or not SYMBOL_RE.match(symbol):
            continue
        if not isinstance(series, dict):
            continue
        cleaned = {
            month: value
            for month, value in series.items()
            if is_month_key(month)
            and isinstance(value, int)
            and not isinstance(value, bool)
            and value >= 0
        }
        if cleaned:
            symbols[symbol] = cleaned

    return {
        "symbols": symbols,
        "sec_symbols": sorted(set(data.get("sec_symbols") or [])),
        "unheld": sorted(set(data.get("unheld") or [])),
        "obv_symbols": sorted(set(data.get("obv_symbols") or [])),
        "ipo_symbols": sorted(set(data.get("ipo_symbols") or [])),
        "discovery": data.get("discovery") if isinstance(data.get("discovery"), dict) else {},
        "coverage": data.get("coverage") if isinstance(data.get("coverage"), dict) else {},
        "updated_ist": data.get("updated_ist") if isinstance(data.get("updated_ist"), str) else "",
    }


MONTH_PROMOTION_COVERAGE = 0.5


def ledger_months(ledger: Mapping) -> List[str]:
    """Every promoted month in the ledger, oldest first.

    A trailing month only counts once at least half of held symbols carry
    it: a partial/interrupted fetch (e.g. ``--limit 10``) must not promote
    a near-empty month into the embedded window, where every other stock
    would show a gap.  Per-symbol values for an unpromoted month stay in
    the ledger and promote automatically once coverage completes."""
    symbols = ledger.get("symbols", {}) or {}
    counts: Dict[str, int] = {}
    for series in symbols.values():
        for month in series:
            counts[month] = counts.get(month, 0) + 1
    months = sorted(counts, key=month_key_sort)
    threshold = max(1, int(MONTH_PROMOTION_COVERAGE * len(symbols) + 0.999))
    while len(months) > 1 and counts[months[-1]] < threshold:
        months.pop()
    return months[-MAX_MONTHS_KEPT:]


def save_history(path: Path, ledger: Mapping) -> None:
    """Trim to the promoted months and write atomically.

    Series entries for unpromoted (partial trailing) months are dropped
    too, keeping the invariant ``series months ⊆ months``: those values
    are simply re-fetched by the next run, which returns the trailing
    four months again."""
    months = ledger_months(ledger)
    oldest = months[0] if len(months) >= MAX_MONTHS_KEPT else None
    allowed = set(months)
    symbols = {}
    for symbol, series in sorted(ledger.get("symbols", {}).items()):
        kept = {
            month: count
            for month, count in series.items()
            if month in allowed and (oldest is None or month >= oldest)
        }
        if kept:
            symbols[symbol] = kept
    payload = {
        "months": months,
        "month_labels": {month: month_label(month) for month in months},
        "symbols": symbols,
        "coverage": dict(ledger.get("coverage") or {}),
        "updated_ist": ledger.get("updated_ist") or "",
        "sec_symbols": sorted(set(ledger.get("sec_symbols") or [])),
        "unheld": sorted(set(ledger.get("unheld") or [])),
        "obv_symbols": sorted(set(ledger.get("obv_symbols") or [])),
        "ipo_symbols": sorted(set(ledger.get("ipo_symbols") or [])),
        "discovery": dict(ledger.get("discovery") or {}),
    }
    try:
        write_atomic(path, json.dumps(payload, separators=(",", ":"), sort_keys=True))
    except OSError as exc:
        print(f"[mf-count] WARNING: cannot write history {path}: {exc}", file=sys.stderr)
        return
    _mirror_legacy_cache(path, months, symbols)


def _mirror_legacy_cache(path: Path, months: Sequence[str], symbols: Mapping[str, Mapping[str, int]]) -> None:
    """Keep the legacy single-month ``mf_count_cache.json`` in step with the ledger.

    Downstream code still falls back to this file, so leaving it frozen on an
    old month would surface stale scheme counts for any symbol missing from the
    rolling ledger.  ``f`` (Rupeevest fincode) is preserved from the old file
    when known.
    """
    if not months:
        return
    legacy_path = Path(path).with_name("mf_count_cache.json")
    try:
        old = json.loads(legacy_path.read_text(encoding="utf-8"))
        if not isinstance(old, dict):
            old = {}
    except (OSError, ValueError):
        old = {}
    latest = months[-1]
    prev = months[-2] if len(months) >= 2 else None
    mirror: Dict[str, dict] = {}
    for symbol, series in symbols.items():
        cur = series.get(latest)
        if not isinstance(cur, int):
            continue
        entry: Dict[str, object] = {
            "c": cur,
            "m1": month_label(latest),
        }
        prv = series.get(prev) if prev else None
        if isinstance(prv, int):
            entry["p"] = prv
            entry["m2"] = month_label(prev)
            entry["mom"] = cur - prv
        old_entry = old.get(symbol)
        if isinstance(old_entry, dict) and isinstance(old_entry.get("f"), int):
            entry["f"] = old_entry["f"]
        mirror[symbol] = entry
    if mirror:
        try:
            write_atomic(legacy_path, json.dumps(mirror, separators=(",", ":"), sort_keys=True))
        except OSError as exc:
            print(f"[mf-count] WARNING: cannot write legacy cache {legacy_path}: {exc}", file=sys.stderr)


def save_retry_queue(path: Path, failures: Mapping[str, str], offered: int) -> None:
    """Write the machine-readable retry queue of symbols still unresolved.

    Removed when the queue is empty so a healthy run leaves no stale artefact.
    """
    path = Path(path)
    if not failures:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return
    payload = {
        "generated_ist": stamp(ist_now()),
        "offered": offered,
        "count": len(failures),
        "symbols": {symbol: str(failures[symbol])[:200] for symbol in sorted(failures)},
    }
    try:
        write_atomic(path, json.dumps(payload, indent=1, sort_keys=True))
    except OSError as exc:
        print(f"[mf-count] WARNING: cannot write retry queue {path}: {exc}", file=sys.stderr)


def load_retry_queue(path: Path) -> List[str]:
    """Symbols recorded in the retry queue ([] when missing or corrupt)."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    symbols = raw.get("symbols") if isinstance(raw, dict) else None
    if not isinstance(symbols, dict):
        return []
    return sorted(s for s in symbols if isinstance(s, str) and SYMBOL_RE.match(s))


def merge_months(ledger: dict, symbol: str, months: Mapping[str, int]) -> int:
    """Merge one stock's months additively; never drop a month already known."""
    series = ledger.setdefault("symbols", {}).setdefault(symbol, {})
    for month, count in months.items():
        if is_month_key(month) and isinstance(count, int) and count >= 0:
            series[month] = count
    return len(series)


def migrate_legacy_cache(history_path: Path, cache_path: Path = LEGACY_CACHE) -> int:
    """Fold the old single-month ``mf_count_cache.json`` into the rolling ledger."""
    try:
        with Path(cache_path).open("r", encoding="utf-8") as stream:
            legacy = json.load(stream)
    except (OSError, ValueError):
        return 0
    if not isinstance(legacy, dict):
        return 0

    ledger = load_history(history_path)
    migrated = 0
    for symbol, entry in legacy.items():
        if not isinstance(entry, dict) or not SYMBOL_RE.match(str(symbol)):
            continue
        month = label_to_key(entry.get("m1"))
        count = entry.get("c")
        if month is None or not isinstance(count, int) or isinstance(count, bool) or count < 0:
            continue
        months = {month: count}
        # The legacy cache also stored the previous month (m2/p); keep it so
        # migrated symbols retain two months instead of collapsing to one.
        prev_month = label_to_key(entry.get("m2"))
        prev_count = entry.get("p")
        if (
            prev_month is not None
            and isinstance(prev_count, int)
            and not isinstance(prev_count, bool)
            and prev_count >= 0
        ):
            months[prev_month] = prev_count
        merge_months(ledger, str(symbol), months)
        migrated += 1
    if migrated:
        ledger["updated_ist"] = stamp(ist_now())
        save_history(history_path, ledger)
    return migrated


# --------------------------------------------------------------------------- #
# Fetch orchestration
# --------------------------------------------------------------------------- #


def select_backfill(
    entries: Mapping[str, int], ledger: Mapping, min_months: int
) -> Dict[str, int]:
    """Entries present in the ledger with fewer than ``min_months`` recorded.

    Only symbols already held (in ``ledger["symbols"]``) and not marked
    unheld qualify, so a backfill never re-fetches complete symbols or the
    no-data list.  Order follows the Rupeevest index (``entries``).
    """
    held = ledger.get("symbols") or {}
    unheld = set(ledger.get("unheld") or [])
    return {
        symbol: fincode
        for symbol, fincode in entries.items()
        if symbol in held and symbol not in unheld and len(held[symbol] or {}) < min_months
    }


def probe_latest_source_month(
    entries: Mapping[str, int],
    timeout: Tuple[int, int] | int = REQUEST_TIMEOUT,
) -> str | None:
    """Probe one liquid stock to detect the newest month served upstream."""
    for candidate in ("RELIANCE", "HDFCBANK", "TCS", "INFY"):
        fincode = entries.get(candidate)
        if not fincode:
            continue
        try:
            detail = fetch_detail(candidate, fincode, timeout=timeout, attempts=2)
        except Exception:  # noqa: BLE001
            continue
        if not detail:
            continue
        months = sorted(extract_months(detail), key=month_key_sort)
        if months:
            return months[-1]
    return None


def resolve_symbols(
    entries: Mapping[str, int],
    ledger: dict,
    refresh: bool = False,
    workers: int = DEFAULT_WORKERS,
    timeout: Tuple[int, int] | int = REQUEST_TIMEOUT,
    attempts: int = 4,
    max_passes: int = 3,
    min_coverage: float = 0.98,
    history_path: Path | None = DEFAULT_HISTORY,
    backfill_min_months: int = 0,
    limit: int | None = None,
    target_month: str | None = None,
    scheme_flows_out: Path | None = None,
    scheme_flows_min_symbols: int = MIN_SYMBOLS_DEFAULT,
    retry_failed: bool = False,
    retry_queue_path: Path | None = DEFAULT_RETRY_QUEUE,
) -> Tuple[Dict[str, int], int]:
    """Resolve scheme counts for every stock, retrying up to ``max_passes``.

    Returns ``(stats, attempted)`` where ``stats`` holds ``fetched`` (symbols now
    in the ledger), ``gone`` (stocks with no fund data), ``pending`` (still
    unresolved) and ``transient`` (throttled failures).

    ``fetch_detail`` builds a private session per call, so no ``requests.Session``
    is ever shared between threads.  The ledger is flushed (and a progress line
    printed) after every :data:`FLUSH_EVERY` completed symbols, not just at the
    end of a pass, so an observer can see live throughput.
    """
    all_symbols = list(entries)
    if backfill_min_months and backfill_min_months > 0:
        # Targeted backfill: only held ledger symbols missing earlier months.
        pending = list(select_backfill(entries, ledger, backfill_min_months))
    elif refresh:
        pending = list(all_symbols)
    elif retry_failed:
        queued = set(load_retry_queue(retry_queue_path)) if retry_queue_path else set()
        pending = [symbol for symbol in all_symbols if symbol in queued]
        if not pending:
            pending = list(all_symbols)
    elif target_month and is_month_key(target_month):
        pending = [
            symbol for symbol in all_symbols
            if target_month not in (ledger["symbols"].get(symbol) or {})
        ]
    else:
        pending = [
            symbol for symbol in all_symbols if not ledger["symbols"].get(symbol)
        ]
    if limit is not None and limit > 0:
        pending = pending[:limit]
    total = len(pending)
    attempted = 0
    gone = 0
    transient = 0
    lock = threading.Lock()
    state = {"done": 0, "since_flush": 0, "started": time.time()}
    flows_mod = None
    flows_ledger: dict | None = None
    if scheme_flows_out is not None:
        try:
            script_dir = str(Path(__file__).resolve().parent)
            if script_dir not in sys.path:
                sys.path.insert(0, script_dir)
            import update_mf_scheme_flows as _flows_mod

            flows_mod = _flows_mod
            flows_ledger = _flows_mod.load_scheme_flows(Path(scheme_flows_out))
        except Exception as exc:  # noqa: BLE001
            print(f"[mf-count] WARNING: scheme flows piggyback disabled: {exc}", file=sys.stderr)
            flows_mod = None
            flows_ledger = None

    def resolved() -> int:
        return sum(1 for symbol in ledger["symbols"] if symbol in entries)

    def flush(note: str) -> None:
        ledger["updated_ist"] = stamp(ist_now())
        ledger["coverage"] = {
            "total_fincodes": len(all_symbols),
            "fetched_fincodes": resolved(),
            "no_holding_fincodes": len(
                [symbol for symbol in all_symbols if symbol in set(ledger["unheld"])]
            ),
        }
        if history_path is not None:
            save_history(history_path, ledger)
        if scheme_flows_out is not None and flows_mod is not None and flows_ledger is not None:
            ok, errs = flows_mod.save_scheme_flows(
                Path(scheme_flows_out),
                flows_ledger,
                min_symbols=scheme_flows_min_symbols,
                allow_partial=False,
            )
            if not ok and errs:
                print(f"[mf-count] scheme flows pending validation: {errs[0]}", flush=True)
        elapsed = max(time.time() - state["started"], 1e-6)
        rate = state["done"] / elapsed
        eta = (total - state["done"]) / rate / 60 if rate > 0 else float("inf")
        print(
            f"[mf-count] {note} | {state['done']}/{total} done, "
            f"{resolved()} symbols in ledger, {gone} no-data, {len(pending)} pending | "
            f"{rate:.2f} sym/s, ETA {eta:.0f} min",
            flush=True,
        )

    for pass_no in range(1, max(1, max_passes) + 1):
        if not pending:
            break
        if pass_no > 1:
            pause = random.uniform(60, 120)
            print(f"[mf-count] pass {pass_no}: cooling down {pause:.0f}s before retrying "
                  f"{len(pending)} symbol(s)", flush=True)
            time.sleep(pause)

        failed: List[str] = []
        failed_errors: Dict[str, str] = {}
        attempted += len(pending)
        state["done"] = 0
        state["since_flush"] = 0
        state["started"] = time.time()

        def worker(chunk: Sequence[str]) -> None:
            nonlocal gone, transient
            for symbol in chunk:
                try:
                    detail = fetch_detail(
                        symbol, entries[symbol], timeout=timeout, attempts=attempts
                    )
                except FilingGone as exc:
                    print(f"[mf-count] {symbol}: {exc} (permanent)", file=sys.stderr, flush=True)
                    with lock:
                        gone += 1
                        ledger["unheld"] = sorted(set(ledger["unheld"]) | {symbol})
                except Exception as exc:  # noqa: BLE001 - never abort the whole pass
                    with lock:
                        transient += 1
                        failed.append(symbol)
                        failed_errors[symbol] = f"{type(exc).__name__}: {exc}"
                    print(f"[mf-count] {symbol}: {exc}", file=sys.stderr, flush=True)
                else:
                    with lock:
                        if detail is None:
                            gone += 1
                            ledger["unheld"] = sorted(set(ledger["unheld"]) | {symbol})
                        else:
                            months = extract_months(detail)
                            if months:
                                merge_months(ledger, symbol, months)
                                if symbol in ledger["unheld"]:
                                    ledger["unheld"] = sorted(set(ledger["unheld"]) - {symbol})
                                if flows_mod is not None and flows_ledger is not None:
                                    extracted = flows_mod.extract_scheme_flows(detail)
                                    if extracted is not None:
                                        flows_mod.merge_symbol_flow(flows_ledger, symbol, extracted)
                            else:
                                ledger["unheld"] = sorted(set(ledger["unheld"]) | {symbol})
                with lock:
                    state["done"] += 1
                    state["since_flush"] += 1
                    due = state["since_flush"] >= FLUSH_EVERY
                    if due:
                        state["since_flush"] = 0
                if due:
                    flush(f"pass {pass_no}/{max_passes}")

        buckets = [pending[index::max(1, workers)] for index in range(max(1, workers))]
        threads = [threading.Thread(target=worker, args=(b,)) for b in buckets if b]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        coverage = len([s for s in all_symbols if ledger["symbols"].get(s)]) / max(1, len(all_symbols))
        pending = failed
        if retry_queue_path is not None:
            remaining_errors = {
                s: failed_errors.get(s, "unresolved after pass")
                for s in pending
            }
            if pass_no >= max(1, max_passes) or coverage >= min_coverage:
                save_retry_queue(retry_queue_path, remaining_errors, len(all_symbols))
        flush(f"pass {pass_no}/{max_passes} complete: {coverage * 100:.1f}% resolved")
        if coverage >= min_coverage:
            print(f"[mf-count] coverage target {min_coverage * 100:.0f}% reached", flush=True)
            break

    if retry_queue_path is not None and not pending:
        save_retry_queue(retry_queue_path, {}, len(all_symbols))

    stats = {
        "fetched": resolved(),
        "gone": len([symbol for symbol in all_symbols if symbol in set(ledger["unheld"])]),
        "pending": len(pending),
        "transient": transient,
        "offered": total,
    }
    return stats, attempted


def apply_universe_discovery(
    ledger: dict,
    *,
    out_path: Path = DEFAULT_OUT,
    timeout: int = REQUEST_TIMEOUT[1],
    force: bool = False,
    project_root: Path = PROJECT_ROOT,
    master: Mapping | None = None,
) -> Dict[str, object]:
    """Union the ledger with NSE master lists, IPOs, historical keys and OBV.

    Production runs (default ``output/nse_mf_count.pine`` or ``force``) refresh
    the live NSE master lists.  Test runs with a custom output path stay
    hermetic and only union the supplied ledger keys.
    """
    production = bool(force) or Path(out_path).resolve() == DEFAULT_OUT.resolve()
    master_payload = master
    if production and master_payload is None:
        try:
            master_payload = symbol_universe.fetch_nse_master(
                timeout=(REQUEST_TIMEOUT[0], max(int(timeout), 30))
            )
            print(
                f"[mf-count] NSE master lists: {len(master_payload['symbols'])} symbols, "
                f"{len(master_payload['recent_ipos'])} recent IPOs"
            )
        except Exception as exc:  # noqa: BLE001 - discovery is best effort
            master_payload = None
            print(
                f"[mf-count] WARNING: NSE master discovery failed ({exc}); "
                "reusing stored universe",
                file=sys.stderr,
            )

    existing = None
    if not production:
        existing = {
            "mf_history": (
                set(ledger.get("symbols") or {})
                | set(ledger.get("unheld") or [])
                | set(ledger.get("sec_symbols") or [])
            )
        }
    universe = symbol_universe.discover_universe(
        master=master_payload,
        project_root=project_root,
        existing=existing,
    )
    sec_union = (
        set(ledger.get("sec_symbols") or [])
        | set(universe["symbols"])
        | set(ledger.get("symbols") or {})
        | set(ledger.get("unheld") or [])
    )
    ledger["sec_symbols"] = sorted(
        symbol for symbol in sec_union if symbol_universe.SYMBOL_RE.match(symbol)
    )
    ledger["obv_symbols"] = list(universe["obv_symbols"])
    ledger["ipo_symbols"] = list(universe["recent_ipos"])
    ledger["discovery"] = {
        "generated_ist": universe.get("generated_ist"),
        "counts": dict(universe.get("counts") or {}),
        "recent_ipos": list(universe.get("recent_ipos") or []),
        "obv_symbols": list(universe.get("obv_symbols") or []),
        "new_symbols": list(universe.get("new_symbols") or []),
        "master_ok": bool(master_payload),
        "errors": dict(universe.get("errors") or {}),
    }
    if production:
        try:
            symbol_universe.save_universe_manifest(universe)
        except OSError as exc:
            print(f"[mf-count] WARNING: cannot write universe manifest: {exc}", file=sys.stderr)
        counts = universe.get("counts") or {}
        print(
            "[mf-count] universe: "
            f"nse={counts.get('nse_master', 0)}, "
            f"ipos={counts.get('recent_ipos', 0)}, "
            f"obv={counts.get('obv', 0)}, "
            f"union={counts.get('union', 0)}"
        )
    return universe


# --------------------------------------------------------------------------- #
# Pine rendering
# --------------------------------------------------------------------------- #

PINE_HEADER = """\
//@version=6
// ==========================================================================
// NSE MF SCHEME COUNT (MUTUAL FUND SCHEMES HOLDING THE STOCK) - AUTO GENERATED
// --------------------------------------------------------------------------
// Source    : {source}
// Months    : {months}  (oldest -> newest)
// Symbols   : {total} tracked by the aggregator, {held} with holdings,
//             {zero} valid NSE equities held by no scheme (shown as "0")
// Generated : {generated}
// Rebuild   : python scripts/gen_mf_count.py
//
// The data block stores one compact record per symbol: "SYM,c1,c2,..." holding
// one scheme count per month in MONTH_LABELS (oldest first), "-" when the stock
// had no row for that month.  SEC_SYMBOLS lists the valid NSE equities that no
// scheme holds, so they render a real 0 instead of n/a.  read_mfc()/mfc_field()
// decode the record for the symbol on the chart.
// ==========================================================================
indicator("NSE MF Scheme Count (Auto)", shorttitle="NSE MF Count", overlay=true, max_lines_count=0, max_labels_count=0, max_boxes_count=0)
"""

PINE_BODY = """
// ----------------------------- Inputs -------------------------------------
grpDisp = "Display"
showHeader = input.bool(false, "Show header banner", group=grpDisp)
monthsToShow = input.int(4, "Months to show", options=[4, 6, 8, 10], tooltip="Displays up to the selected number of recent months available in the rolling history. A month the stock has no data for shows an em dash.", group=grpDisp)
layoutMode = input.string("Horizontal", "Table layout", options=["Horizontal", "Vertical"], tooltip="Horizontal: the months run left to right in one compact row. Vertical: two columns with the newest month first.", group=grpDisp)
showZeroForUnheldNse = input.bool(true, "Show 0 for NSE stocks with no MF holdings", tooltip="A valid NSE stock that no scheme holds records a real 0. Turn this off to show n/a for those instead.", group=grpDisp)

grpTbl = "Table"
posIn = input.string("Top right", "Table position", options=["Top right", "Middle right", "Bottom right", "Top left", "Middle left", "Bottom left", "Top center", "Middle center", "Bottom center"], group=grpTbl)
sizeIn = input.string("Small", "Text size", options=["Tiny", "Small", "Normal", "Large"], group=grpTbl)

grpStyle = "Style"
colorTrend = input.bool(true, "Color counts by trend", tooltip="Green when the count rose from the previous month, red when it fell, neutral when flat or unknown.", group=grpStyle)
bgIn = input.color(color.new(#131722, 12), "Panel background", group=grpStyle)
hdIn = input.color(color.new(#2962FF, 20), "Header background", group=grpStyle)
txIn = input.color(#E8EAED, "Text colour", group=grpStyle)
goodIn = input.color(#26A69A, "Rising count", group=grpStyle)
badIn = input.color(#EF5350, "Falling count", group=grpStyle)

grpSym = "Symbol"
symIn = input.string("", "Symbol override", tooltip="Leave blank to use the chart symbol", group=grpSym)

// --------------------------- Constants ------------------------------------
GENERATED_IST = "{generated}"
N_MONTHS = {months_available}
MONTH_LABELS = {month_labels}

// --------------------- Table position / text size -------------------------
tblPos = switch posIn
    "Top right" => position.top_right
    "Middle right" => position.middle_right
    "Bottom right" => position.bottom_right
    "Top left" => position.top_left
    "Middle left" => position.middle_left
    "Bottom left" => position.bottom_left
    "Top center" => position.top_center
    "Middle center" => position.middle_center
    "Bottom center" => position.bottom_center
    => position.top_right

tblSize = switch sizeIn
    "Tiny" => size.tiny
    "Normal" => size.normal
    "Large" => size.large
    => size.small

// ---------------------- Embedded holdings records -------------------------
{data_block}

// read_mfc(): locate the compact record for one symbol, "" when untracked.
read_mfc(array<string> chunks, string sym) =>
    string payload = ""
    int n = array.size(chunks)
    if n > 0
        for i = 0 to n - 1
            if str.length(payload) == 0
                string[] tokens = str.split(array.get(chunks, i), ";")
                for j = 0 to array.size(tokens) - 1
                    string token = array.get(tokens, j)
                    if str.startswith(token, sym + ",")
                        payload := str.substring(token, str.length(sym) + 1)
    payload

// mfc_field(): decode one month's scheme count (index 0 = oldest month).
mfc_field(string payload, int index) =>
    float result = na
    string[] fields = str.split(payload, ",")
    if array.size(fields) > index
        string raw = array.get(fields, index)
        if raw != "-"
            float parsed = str.tonumber(raw)
            if not na(parsed)
                result := parsed
    result

month_txt(int index) =>
    array.size(MONTH_LABELS) > index ? array.get(MONTH_LABELS, index) : "-"

// is_nse_symbol(): exact membership in the official NSE equity list.
is_nse_symbol(string sym) =>
    str.contains(SEC_SYMBOLS, "," + sym + ",")

fmt_count(float value) =>
    na(value) ? "n/a" : str.tostring(value, "#")

// ------------------------ Current symbol / data ---------------------------
chartSym = str.upper(str.replace(str.replace(syminfo.ticker, ".NS", ""), "NSE:", ""))
overrideSym = str.upper(str.trim(symIn))
sym = overrideSym != "" ? overrideSym : chartSym

payload = read_mfc(MF_CHUNKS, sym)
hasHoldings = str.length(payload) > 0
isNse = is_nse_symbol(sym)
zeroOnly = isNse and not hasHoldings

// "0" = a real NSE stock no scheme holds; "n/a" = unknown ticker or no data.
count_of(int index) =>
    hasHoldings ? mfc_field(payload, index) : zeroOnly and showZeroForUnheldNse ? 0.0 : na

count_color(int index) =>
    float value = count_of(index)
    float previous = index > 0 ? count_of(index - 1) : na
    color out = txIn
    if colorTrend and not na(value) and not na(previous)
        out := value > previous ? goodIn : value < previous ? badIn : txIn
    out

// ------------------------------- Table ------------------------------------
shown = math.min(math.max(monthsToShow, 1), N_MONTHS)
vertical = layoutMode == "Vertical"
hdrRows = showHeader ? 1 : 0
bodyRows = vertical ? shown + 1 : 2

var table info = table.new(tblPos, vertical ? 2 : shown + 1, hdrRows + bodyRows, bgcolor=bgIn)

if barstate.islast
    int r0 = hdrRows
    if showHeader
        table.cell(info, 0, 0, "NSE MF SCHEME COUNT", text_color=color.white, text_size=tblSize, bgcolor=hdIn, text_halign=text.align_left)
        table.merge_cells(info, 0, 0, vertical ? 1 : shown, 0)

    if vertical
        table.cell(info, 0, r0, "Symbol", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(info, 1, r0, sym, text_color=color.white, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
        for i = 1 to shown
            int index = shown - i
            table.cell(info, 0, r0 + i, month_txt(index), text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
            table.cell(info, 1, r0 + i, fmt_count(count_of(index)), text_color=count_color(index), text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
    else
        table.cell(info, 0, r0, "Symbol", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
        for i = 1 to shown
            table.cell(info, i, r0, month_txt(i - 1), text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
        table.cell(info, 0, r0 + 1, sym, text_color=color.white, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
        for i = 1 to shown
            table.cell(info, i, r0 + 1, fmt_count(count_of(i - 1)), text_color=count_color(i - 1), text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
"""


def build_chunks(records: Sequence[str], limit: int = MAX_CHUNK_CHARS) -> List[str]:
    """Pack ``;``-terminated symbol records into strings of <= ``limit`` chars.

    The returned literals are the exact contents of the emitted Pine strings, so
    every one of them is hard-capped at ``limit`` characters. A single record
    longer than ``limit`` is impossible in practice (a symbol plus one short
    number per month), but it is truncated here rather than allowed to blow up
    the emitted literal.
    """
    if limit <= 0:
        raise ValueError("limit must be positive")
    chunks: List[str] = []
    current = ""
    for record in records:
        token = record + ";"
        if len(token) > limit:
            # Never emit an over-long literal: split on record boundaries.
            for start in range(0, len(token), limit):
                piece = token[start:start + limit]
                if current:
                    chunks.append(current)
                    current = ""
                if len(piece) == limit:
                    chunks.append(piece)
                else:
                    current = piece
            continue
        if len(current) + len(token) > limit:
            chunks.append(current)
            current = token
        else:
            current += token
    if current:
        chunks.append(current)
    assert all(len(chunk) <= limit for chunk in chunks), "chunk exceeds the cap"
    return chunks


def _array_block(name: str, chunks: Sequence[str]) -> str:
    if not chunks:
        return f"var array<string> {name} = array.new<string>()"
    lines = [f"var array<string> {name} = array.from("]
    for index, chunk in enumerate(chunks):
        suffix = ")" if index == len(chunks) - 1 else ","
        lines.append(f'     "{chunk}"{suffix}')
    return "\n".join(lines)


def render_pine(
    ledger: Mapping,
    sec_symbols: Sequence[str],
    months: Sequence[str],
    generated_ist: datetime,
    limit: int = MAX_CHUNK_CHARS,
) -> Tuple[str, Dict[str, int]]:
    """Render the complete Pine v6 script plus a few sizing statistics."""
    months = list(months)[-MAX_MONTHS_EMBEDDED:]
    held = {symbol: dict(series) for symbol, series in ledger.get("symbols", {}).items()}
    sec_set = {str(symbol).upper() for symbol in sec_symbols}

    records: List[str] = []
    for symbol in sorted(held):
        series = held[symbol]
        cells = [
            str(series[month]) if isinstance(series.get(month), int) else "-"
            for month in months
        ]
        records.append(symbol + "," + ",".join(cells))

    # Every other valid NSE equity is held by no scheme -> a real 0.
    zero_symbols = sorted(
        symbol for symbol in (sec_set - set(held)) if SYMBOL_RE.match(symbol)
    )

    record_chunks = build_chunks(records, limit)
    sec_chunks = build_chunks(zero_symbols, limit)
    month_labels = (
        "array.from({})".format(", ".join(f'"{month_label(month)}"' for month in months))
        if months
        else "array.new<string>()"
    )

    header = PINE_HEADER.format(
        source=STOCK_DETAIL_URL,
        months=", ".join(month_label(month) for month in months) or "none",
        total=ledger.get("coverage", {}).get("total_fincodes", len(held) + len(zero_symbols)),
        held=len(held),
        zero=len(zero_symbols),
        generated=stamp(generated_ist),
    )
    body = PINE_BODY.format(
        months_available=len(months),
        month_labels=month_labels,
        generated=stamp(generated_ist),
        data_block=_array_block("MF_CHUNKS", record_chunks),
    )

    if sec_chunks:
        # One chunk per line-assigned variable, then a single-line concat of
        # the short names: Pine v6 rejects multi-line `+` continuations whose
        # following line is indented by 0 or a multiple of 4 spaces (CE10156).
        sec_lines = [
            "// The complete official NSE equity list, which is how an unheld",
            "// stock is proven to be a real 0 rather than an unknown ticker.",
        ]
        sec_lines += [
            f'var string SEC{index} = "{chunk}"'
            for index, chunk in enumerate(sec_chunks)
        ]
        joined = " + ".join(f"SEC{index}" for index in range(len(sec_chunks)))
        sec_lines.append(f'var string SEC_SYMBOLS = "," + {joined} + ","')
        sec_decl = "\n".join(sec_lines)
    else:
        sec_decl = 'var string SEC_SYMBOLS = ","'
    marker = "// is_nse_symbol(): exact membership in the official NSE equity list."
    body = body.replace(marker, sec_decl + "\n\n" + marker)

    stats = {
        "held": len(held),
        "zero": len(zero_symbols),
        "months": len(months),
        "record_chunks": len(record_chunks),
        "sec_chunks": len(sec_chunks),
        "records": len(records),
    }
    return header + body, stats


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _keep_existing(out_path: Path, reason: str) -> int:
    """Warn, preserve any existing output untouched, exit cleanly (code 0)."""
    exists = out_path.exists()
    print(f"[mf-count] WARNING: {reason}", file=sys.stderr)
    if exists:
        print(
            f"[mf-count] SKIPPED       existing file preserved unchanged "
            f"({out_path.stat().st_size:,} bytes): {out_path}",
            file=sys.stderr,
        )
        return 0
    print(
        f"[mf-count] FAILED        no existing output to fall back on: {out_path}",
        file=sys.stderr,
    )
    return 1


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate output/nse_mf_count.pine from monthly MF portfolio disclosures"
    )
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="output .pine path")
    parser.add_argument("--history", default=str(DEFAULT_HISTORY),
                        help="rolling multi-month ledger path")
    parser.add_argument("--timeout", type=int, default=REQUEST_TIMEOUT[1],
                        help="read timeout in seconds (connect timeout is fixed at "
                             f"{REQUEST_TIMEOUT[0]}s)")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS,
                        help="parallel stocks; each worker builds its own session. "
                             "The host throttles above ~2-3")
    parser.add_argument("--attempts", type=int, default=4, help="attempts per stock")
    parser.add_argument("--max-passes", type=int, default=3,
                        help="retry passes over temporarily failed symbols")
    parser.add_argument("--min-coverage", type=float, default=0.98,
                        help="stop retrying once this share of stocks is resolved")
    parser.add_argument("--min-symbols", type=int, default=MIN_SYMBOLS_DEFAULT,
                        help="refuse to overwrite below this many resolved symbols")
    parser.add_argument("--chunk-size", type=int, default=MAX_CHUNK_CHARS,
                        help="max characters per emitted string literal")
    parser.add_argument("--refresh", action="store_true", help="re-fetch resolved symbols")
    parser.add_argument("--force-latest", action="store_true",
                        help="alias for --refresh-if-stale: always probe upstream and "
                             "fetch every symbol missing the newest month")
    parser.add_argument(
        "--refresh-if-stale",
        action="store_true",
        help="probe upstream for a newer month and fetch any symbols missing it",
    )
    parser.add_argument("--target-month", default="",
                        help="fetch every symbol missing this YYYY-MM month")
    parser.add_argument("--retry-failed", action="store_true",
                        help="only retry symbols listed in data/failed_symbols.json")
    parser.add_argument("--retry-queue", default=str(DEFAULT_RETRY_QUEUE),
                        help="path for the machine-readable failed-symbol retry queue")
    parser.add_argument(
        "--scheme-flows-out",
        default="",
        help="optional path to also emit data/mf_scheme_flows.json in the same pass",
    )
    parser.add_argument("--backfill-min-months", type=int, default=0,
                        help="only re-fetch held ledger symbols with fewer than N "
                             "recorded months (e.g. 4 backfills the legacy-migrated "
                             "symbols missing Jul/Aug); 0 disables (default)")
    parser.add_argument("--limit", type=int, default=None,
                        help="optional smoke-test override: only the first N symbols "
                             "(default: full universe, no cap)")
    parser.add_argument("--no-flush", action="store_true",
                        help="do not write the ledger while fetching")
    parser.add_argument("--refresh-sec", action="store_true",
                        help="refresh the NSE master lists even if one is already stored")
    parser.add_argument("--discover-universe", action="store_true",
                        help="force live NSE master + IPO + OBV universe discovery "
                             "(automatic for the default output path)")
    parser.add_argument(
        "--no-combined",
        action="store_true",
        help="do not rebuild output/nse_all_in_one.pine afterwards "
        "(default: rebuilt automatically when writing the default output)",
    )
    parser.add_argument("--from-cache-only", action="store_true",
                        help="render from the ledger without any downloads")
    args = parser.parse_args(list(argv) if argv is not None else None)

    out_path = Path(args.out)
    history_path = Path(args.history)

    ledger = load_history(history_path)
    if not ledger["symbols"]:
        migrated = migrate_legacy_cache(history_path)
        if migrated:
            print(f"[mf-count] migrated {migrated} symbols from the legacy cache")
            ledger = load_history(history_path)

    entries: Dict[str, int] = {}
    stats: Dict[str, int] = {}
    # Hard per-request bound: (connect, read).  A stalled body raises a
    # RequestException that the retry/cooldown logic handles.
    request_timeout = (REQUEST_TIMEOUT[0], max(int(args.timeout), 2))
    if not args.from_cache_only:
        session = build_session()
        try:
            records = fetch_stock_list(session, timeout=request_timeout)
        except SourceUnavailable as exc:
            return _keep_existing(out_path, f"stock index unreachable ({exc})")
        finally:
            session.close()

        entries = parse_stock_list(records)
        print(f"[mf-count] stock index: {len(records)} records, {len(entries)} NSE symbols")
        if len(entries) < args.min_symbols:
            return _keep_existing(
                out_path,
                f"only {len(entries)} symbols in the stock index "
                f"(need >= {args.min_symbols}); the source may serve a partial page",
            )
        if args.backfill_min_months and args.backfill_min_months > 0:
            targeted = select_backfill(entries, ledger, args.backfill_min_months)
            print(f"[mf-count] backfill (<{args.backfill_min_months} months): "
                  f"{len(targeted)} symbols targeted")
        if args.limit is not None and args.limit > 0:
            print(f"[mf-count] --limit applied: first {args.limit} targeted symbols")

        target_month: str | None = None
        refresh_if_stale = args.refresh_if_stale or args.force_latest

        if args.target_month:
            if not is_month_key(args.target_month):
                return _keep_existing(out_path, f"invalid --target-month {args.target_month!r}")
            target_month = args.target_month
            print(f"[mf-count] explicit target month: {target_month}", flush=True)

        if target_month is None and refresh_if_stale and not args.refresh and not args.backfill_min_months:
            local_months = ledger_months(ledger)
            local_latest = local_months[-1] if local_months else None
            upstream_latest = probe_latest_source_month(entries, timeout=request_timeout)
            print(
                f"[mf-count] freshness probe: local={local_latest or 'none'} "
                f"upstream={upstream_latest or 'unknown'}",
                flush=True,
            )
            if upstream_latest and (not local_latest or upstream_latest > local_latest):
                target_month = upstream_latest
                print(
                    f"[mf-count] newer month {upstream_latest} detected; "
                    f"fetching symbols missing {upstream_latest}",
                    flush=True,
                )
            elif upstream_latest and args.scheme_flows_out:
                # If scheme flows file is missing/empty, still refresh once to seed it.
                flows_p = Path(args.scheme_flows_out)
                if not flows_p.exists() or flows_p.stat().st_size < 1000:
                    target_month = upstream_latest
                    print(
                        f"[mf-count] scheme flows file missing/incomplete; "
                        f"fetching symbols for {upstream_latest}",
                        flush=True,
                    )

        started = time.time()
        stats, attempted = resolve_symbols(
            entries,
            ledger,
            refresh=args.refresh,
            workers=max(1, args.workers),
            timeout=request_timeout,
            attempts=args.attempts,
            max_passes=args.max_passes,
            min_coverage=args.min_coverage,
            history_path=None if args.no_flush else history_path,
            backfill_min_months=args.backfill_min_months,
            limit=args.limit,
            target_month=target_month,
            scheme_flows_out=Path(args.scheme_flows_out) if args.scheme_flows_out else None,
            scheme_flows_min_symbols=args.min_symbols,
            retry_failed=args.retry_failed,
            retry_queue_path=Path(args.retry_queue),
        )
        elapsed = time.time() - started
        print(f"[mf-count] resolved {stats['fetched']}/{len(entries)} symbols "
              f"({stats['gone']} without holdings, {stats['pending']} pending) "
              f"in {elapsed:.0f}s from {attempted} fetch attempts")

        if stats["fetched"] < args.min_symbols:
            return _keep_existing(
                out_path,
                f"only {stats['fetched']} resolved symbols (need >= {args.min_symbols}); "
                f"{stats['pending']} pending means the source is still throttling this IP",
            )

    discovery_info = apply_universe_discovery(
        ledger,
        out_path=out_path,
        timeout=args.timeout,
        force=args.refresh_sec or args.discover_universe,
    )
    sec_symbols: List[str] = list(ledger.get("sec_symbols") or [])
    master_ok = bool((ledger.get("discovery") or {}).get("master_ok"))
    if (not sec_symbols or args.refresh_sec) and not master_ok:
        try:
            sec_symbols = fetch_sec_symbols(timeout=max(args.timeout, 45))
            ledger["sec_symbols"] = sorted(
                set(sec_symbols) | set(ledger.get("sec_symbols") or [])
            )
            sec_symbols = ledger["sec_symbols"]
            print(f"[mf-count] NSE equity list: {len(sec_symbols)} symbols")
        except SourceUnavailable as exc:
            if not sec_symbols:
                return _keep_existing(
                    out_path, f"cannot prove which NSE stocks are unheld ({exc})"
                )
            print(f"[mf-count] WARNING: NSE list unavailable ({exc}); "
                  f"reusing {len(sec_symbols)} stored symbols", file=sys.stderr)

    months = ledger_months(ledger)[-MAX_MONTHS_EMBEDDED:]
    if not months:
        return _keep_existing(out_path, "no months in the rolling history")

    if entries:
        ledger["coverage"] = {
            "total_fincodes": len(entries),
            "fetched_fincodes": len(
                [symbol for symbol in entries if ledger["symbols"].get(symbol)]
            ),
            "no_holding_fincodes": len(
                [symbol for symbol in entries if symbol in set(ledger["unheld"])]
            ),
        }
    ledger["updated_ist"] = stamp(ist_now())
    save_history(history_path, ledger)

    pine, sizing = render_pine(ledger, sec_symbols, months, ist_now(), limit=args.chunk_size)
    if len(pine) > MAX_PINE_CHARS:
        return _keep_existing(
            out_path,
            f"rendered {len(pine):,} chars, above the {MAX_PINE_CHARS:,} safety cap",
        )
    if len(ledger["symbols"]) < args.min_symbols:
        return _keep_existing(
            out_path,
            f"only {len(ledger['symbols'])} usable symbols in the ledger "
            f"(need >= {args.min_symbols})",
        )

    write_atomic(out_path, pine)
    print(f"[mf-count] wrote {out_path}  ({len(pine):,} chars)")
    print(f"[mf-count]   months          : {', '.join(month_label(m) for m in months)}")
    print(f"[mf-count]   held symbols    : {sizing['held']} "
          f"({sizing['records']} record(s) in {sizing['record_chunks']} chunk(s))")
    print(f"[mf-count]   zero-held (NSE) : {sizing['zero']} "
          f"({sizing['sec_chunks']} chunk(s))")
    print(f"[mf-count]   history ledger  : {history_path}")

    # Keep the All-in-One bundle in lock-step with the fresh ledger so a
    # standalone MF refresh can never leave stale outputs behind.
    if not args.no_combined and out_path == DEFAULT_OUT:
        try:
            import gen_combined

            gen_combined.rebuild_after_refresh(mf_history=history_path)
        except Exception as exc:  # noqa: BLE001
            print(f"[mf-count] WARNING: All-in-One auto-rebuild skipped: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
