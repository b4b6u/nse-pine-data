#!/usr/bin/env python3
"""Generate ``data/mf_scheme_flows.json`` — scheme-level monthly mutual-fund
gross flows (active vs passive split), 3-month net-buyers history, and top 5
holding funds per NSE symbol.

Data source (free, public, no API key): Rupeevest's ``get_stock_detail_new``
JSON payload, which returns each holding scheme's name (``s_name1``), AMC
(``fund_house``), ``schemecode``, ``percent_aum``, and four trailing monthly
share counts (``month_name_1`` newest .. ``month_name_4`` oldest).

Safety:
* Validates schema, month keys, arithmetic invariants, and minimum symbol
  count before replacing the output file atomically.
* Preserves prior ``history_3m`` entries across runs so 3-month streaks
  accumulate cleanly.
* Can run standalone OR be imported by ``gen_mf_count.py`` so both
  ``mf_history.json`` and ``mf_scheme_flows.json`` build in a single scrape pass.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Tuple

import requests

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
DEFAULT_OUT = PROJECT_ROOT / "data" / "mf_scheme_flows.json"

BASE_URL = "https://www.rupeevest.com"
STOCK_LIST_URL = BASE_URL + "/mf_stock_portfolio/get_search_data_stock"
STOCK_DETAIL_URL = BASE_URL + "/mf_stock_portfolio/get_stock_detail_new"
STOCK_PAGE_URL = BASE_URL + "/Mutual-Fund-Holdings/{fincode}"
HOLDINGS_PAGE = BASE_URL + "/Mutual-Fund-Holdings"
SOURCE_ID = "rupeevest/get_stock_detail_new"

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

IST = timezone(timedelta(hours=5, minutes=30), "IST")
MONTH_ABBR = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)
MONTH_KEY_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
MONTH_LABEL_RE = re.compile(r"^([A-Za-z]{3})-(\d{2})$")
SYMBOL_RE = re.compile(r"^[A-Z0-9&.\-]{1,20}$")
CSRF_RE = re.compile(r"""name=["']csrf-token["']\s+content=["']([^"']+)["']""")

PASSIVE_NAME_RE = re.compile(
    r"\b("
    r"etf|exchange\s+traded|index\s+fund|index\s+dir|index\s+reg|index|"
    r"bees|nifty\s*\d+|sensex|bse\s*\d+|bse\s+select|bse\s+midcap|bse\s+smallcap|"
    r"equal\s+weight|momentum\s+\d+|alpha\s+\d+|value\s+\d+|quality\s+\d+|low\s+vol|"
    r"fof|fund\s+of\s+funds"
    r")\b",
    re.IGNORECASE,
)

REQUEST_TIMEOUT = (8, 12)
DEFAULT_WORKERS = 2
MIN_SYMBOLS_DEFAULT = 200
FLUSH_EVERY = 15
JITTER = (0.35, 0.75)
COOLDOWN_STEPS = (15, 30, 60)
MONTH_PROMOTION_COVERAGE = 0.5


class SourceUnavailable(RuntimeError):
    """Raised when the upstream source is unreachable or throttled."""


def ist_now() -> datetime:
    return datetime.now(IST)


def stamp(value: datetime) -> str:
    return value.astimezone(IST).strftime("%d-%b-%Y %H:%M IST")


def is_month_key(value: object) -> bool:
    return isinstance(value, str) and bool(MONTH_KEY_RE.match(value))


def label_to_key(label: object) -> str | None:
    if not isinstance(label, str):
        return None
    match = MONTH_LABEL_RE.match(label.strip())
    if not match:
        return None
    abbr = match.group(1).capitalize()
    if abbr not in MONTH_ABBR:
        return None
    return f"20{match.group(2)}-{MONTH_ABBR.index(abbr) + 1:02d}"


def month_key_sort(key: str) -> Tuple[int, int]:
    y, m = key.split("-")
    return int(y), int(m)


def _to_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _held_qty(value: Any) -> float:
    num = _to_number(value)
    if num is None or num <= 0:
        return 0.0
    return num


def is_passive_scheme(scheme_name: object) -> bool:
    text = str(scheme_name or "").strip()
    return bool(text and PASSIVE_NAME_RE.search(text))


def _dedupe_rows(rows: Sequence[Any]) -> List[Mapping[str, Any]]:
    unique: Dict[object, Mapping[str, Any]] = {}
    for pos, row in enumerate(rows):
        if not isinstance(row, Mapping):
            continue
        code = row.get("schemecode")
        key = code if code is not None else ("name", str(row.get("s_name1") or "").strip(), pos)
        unique.setdefault(key, row)
    return list(unique.values())


def write_atomic(path: Path, text: str) -> None:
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


def extract_scheme_flows(detail: Mapping[str, Any]) -> Dict[str, Any] | None:
    """Extract active/passive holders, gross MoM flows, 3M history, and top 5 funds."""
    raw_rows = detail.get("stock_data") if isinstance(detail, Mapping) else None
    if not isinstance(raw_rows, list) or not raw_rows:
        return None

    col_pairs: List[Tuple[str, str]] = []
    seen_months: set[str] = set()
    for idx in (1, 2, 3, 4):
        field = f"month_name_{idx}"
        key = label_to_key(detail.get(field))
        if key is None or key in seen_months:
            continue
        seen_months.add(key)
        col_pairs.append((key, field))
    if not col_pairs:
        return None

    col_pairs.sort(key=lambda item: month_key_sort(item[0]))
    rows = _dedupe_rows(raw_rows)
    if not rows:
        return None

    history: List[Dict[str, Any]] = []
    for pos in range(1, len(col_pairs)):
        _prev_m, prev_f = col_pairs[pos - 1]
        cur_m, cur_f = col_pairs[pos]
        bought = 0
        new_entries = 0
        sold = 0
        sold_out = 0
        for row in rows:
            if is_passive_scheme(row.get("s_name1")):
                continue
            q_prev = _held_qty(row.get(prev_f))
            q_cur = _held_qty(row.get(cur_f))
            if q_prev == 0 and q_cur == 0:
                continue
            if q_prev == 0 and q_cur > 0:
                bought += 1
                new_entries += 1
            elif q_prev > 0 and q_cur == 0:
                sold += 1
                sold_out += 1
            elif q_cur > q_prev:
                bought += 1
            elif q_cur < q_prev:
                sold += 1
        history.append(
            {
                "month": cur_m,
                "bought": bought,
                "new_entries": new_entries,
                "sold": sold,
                "sold_out": sold_out,
                "net_buyers": bought - sold,
            }
        )

    latest_month, latest_field = col_pairs[-1]
    prev_month, prev_field = col_pairs[-2] if len(col_pairs) >= 2 else (None, None)

    active_holders = 0
    passive_holders = 0
    active_candidates: List[Dict[str, Any]] = []
    all_candidates: List[Dict[str, Any]] = []

    for row in rows:
        q_cur = _held_qty(row.get(latest_field))
        if q_cur <= 0:
            continue
        name = str(row.get("s_name1") or "").strip()
        if not name:
            continue
        passive = is_passive_scheme(name)
        if passive:
            passive_holders += 1
        else:
            active_holders += 1

        pct_raw = _to_number(row.get("percent_aum"))
        if pct_raw is not None and pct_raw >= 0:
            q_prev = _held_qty(row.get(prev_field)) if prev_field else None
            if q_prev is None:
                action = "held"
            elif q_prev == 0:
                action = "new"
            elif q_cur > q_prev:
                action = "added"
            elif q_cur < q_prev:
                action = "cut"
            else:
                action = "held"
            fund_entry = {
                "scheme_name": name,
                "amc": str(row.get("fund_house") or "").strip(),
                "pct_of_fund": round(pct_raw, 2),
                "is_passive": passive,
                "action": action,
            }
            all_candidates.append(fund_entry)
            if not passive:
                active_candidates.append(fund_entry)

    pool = active_candidates if active_candidates else all_candidates
    pool.sort(key=lambda item: (-item["pct_of_fund"], item["scheme_name"]))
    top_5_funds = pool[:5]

    if history:
        latest_flow = history[-1]
        bought = latest_flow["bought"]
        new_entries = latest_flow["new_entries"]
        sold = latest_flow["sold"]
        sold_out = latest_flow["sold_out"]
        net_buyers = latest_flow["net_buyers"]
    else:
        bought = new_entries = sold = sold_out = net_buyers = 0

    history_3m = [
        {
            "month": item["month"],
            "net_buyers": item["net_buyers"],
            "bought": item["bought"],
            "sold": item["sold"],
        }
        for item in history[-3:]
    ]

    return {
        "month": latest_month,
        "prev_month": prev_month,
        "entry": {
            "active_holders": active_holders,
            "passive_holders": passive_holders,
            "total_holders": active_holders + passive_holders,
            "bought": bought,
            "new_entries": new_entries,
            "sold": sold,
            "sold_out": sold_out,
            "net_buyers": net_buyers,
            "history_3m": history_3m,
            "top_5_funds": top_5_funds,
        },
    }


def merge_history_3m(
    existing: Sequence[Mapping[str, Any]] | None,
    incoming: Sequence[Mapping[str, Any]] | None,
) -> List[Dict[str, Any]]:
    merged: Dict[str, Dict[str, Any]] = {}
    for source in (existing or (), incoming or ()):
        for row in source:
            if not isinstance(row, Mapping):
                continue
            m = row.get("month")
            if not is_month_key(m):
                continue
            bought = int(row.get("bought") or 0)
            sold = int(row.get("sold") or 0)
            net_buyers = int(row.get("net_buyers") if row.get("net_buyers") is not None else bought - sold)
            merged[str(m)] = {
                "month": str(m),
                "net_buyers": net_buyers,
                "bought": max(0, bought),
                "sold": max(0, sold),
            }
    keys = sorted(merged, key=month_key_sort)[-3:]
    return [merged[k] for k in keys]


def load_scheme_flows(path: Path) -> Dict[str, Any]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    symbols = raw.get("symbols") if isinstance(raw.get("symbols"), dict) else {}
    cleaned: Dict[str, Dict[str, Any]] = {}
    for sym, entry in symbols.items():
        if not isinstance(sym, str) or not SYMBOL_RE.match(sym.upper()):
            continue
        if isinstance(entry, dict):
            cleaned[sym.upper()] = dict(entry)
    return {
        "month": raw.get("month") if is_month_key(raw.get("month")) else "",
        "prev_month": raw.get("prev_month") if is_month_key(raw.get("prev_month")) else "",
        "updated_ist": str(raw.get("updated_ist") or ""),
        "source": str(raw.get("source") or SOURCE_ID),
        "symbol_count": len(cleaned),
        "symbols": cleaned,
    }


def merge_symbol_flow(
    ledger: Dict[str, Any],
    symbol: str,
    extracted: Mapping[str, Any],
) -> None:
    norm_sym = symbol.strip().upper()
    if not norm_sym or not SYMBOL_RE.match(norm_sym):
        return
    entry = dict(extracted["entry"])
    existing = ledger.setdefault("symbols", {}).get(norm_sym) or {}
    entry["history_3m"] = merge_history_3m(
        existing.get("history_3m") if isinstance(existing, Mapping) else None,
        entry.get("history_3m"),
    )
    month = extracted.get("month")
    prev_month = extracted.get("prev_month")
    if is_month_key(month):
        entry["_month"] = month
    if is_month_key(prev_month):
        entry["_prev_month"] = prev_month
    ledger["symbols"][norm_sym] = entry


def finalize_payload(
    ledger: Mapping[str, Any],
    *,
    updated_ist: str | None = None,
) -> Dict[str, Any]:
    raw_symbols = ledger.get("symbols") if isinstance(ledger.get("symbols"), Mapping) else {}
    month_counts: Dict[str, int] = {}
    prev_by_month: Dict[str, Dict[str, int]] = {}
    for entry in raw_symbols.values():
        if not isinstance(entry, Mapping):
            continue
        m = entry.get("_month") or ledger.get("month")
        pm = entry.get("_prev_month") or ledger.get("prev_month")
        if is_month_key(m):
            month_counts[str(m)] = month_counts.get(str(m), 0) + 1
            if is_month_key(pm):
                bucket = prev_by_month.setdefault(str(m), {})
                bucket[str(pm)] = bucket.get(str(pm), 0) + 1

    if month_counts:
        total = max(1, len(raw_symbols))
        threshold = max(1, int(MONTH_PROMOTION_COVERAGE * total + 0.999))
        promoted = [m for m in sorted(month_counts, key=month_key_sort) if month_counts[m] >= threshold]
        month = promoted[-1] if promoted else max(month_counts, key=lambda m: (month_counts[m], month_key_sort(m)))
        prev_candidates = prev_by_month.get(month) or {}
        prev_month = max(prev_candidates, key=lambda p: prev_candidates[p]) if prev_candidates else ""
    else:
        month = str(ledger.get("month") or "")
        prev_month = str(ledger.get("prev_month") or "")

    symbols_out: Dict[str, Dict[str, Any]] = {}
    for sym in sorted(raw_symbols):
        entry = raw_symbols[sym]
        if not isinstance(entry, Mapping):
            continue
        active = int(entry.get("active_holders") or 0)
        passive = int(entry.get("passive_holders") or 0)
        bought = int(entry.get("bought") or 0)
        new_entries = int(entry.get("new_entries") or 0)
        sold = int(entry.get("sold") or 0)
        sold_out = int(entry.get("sold_out") or 0)
        symbols_out[sym] = {
            "active_holders": max(0, active),
            "passive_holders": max(0, passive),
            "total_holders": max(0, active) + max(0, passive),
            "bought": max(0, bought),
            "new_entries": max(0, min(new_entries, bought)) if bought else 0,
            "sold": max(0, sold),
            "sold_out": max(0, min(sold_out, sold)) if sold else 0,
            "net_buyers": max(0, bought) - max(0, sold),
            "history_3m": merge_history_3m(None, entry.get("history_3m")),
            "top_5_funds": list(entry.get("top_5_funds") or [])[:5],
        }

    return {
        "month": month,
        "prev_month": prev_month,
        "updated_ist": updated_ist or str(ledger.get("updated_ist") or stamp(ist_now())),
        "source": SOURCE_ID,
        "symbol_count": len(symbols_out),
        "symbols": symbols_out,
    }


def validate_scheme_flows(payload: Any, *, min_symbols: int = MIN_SYMBOLS_DEFAULT) -> List[str]:
    errors: List[str] = []
    if not isinstance(payload, dict):
        return ["payload is not a JSON object"]
    for key in ("month", "prev_month", "updated_ist", "source", "symbol_count", "symbols"):
        if key not in payload:
            errors.append(f"missing top-level key: {key}")
    if not is_month_key(payload.get("month")):
        errors.append(f"invalid month: {payload.get('month')!r}")
    symbols = payload.get("symbols")
    if not isinstance(symbols, dict):
        errors.append("symbols is not an object")
        return errors
    if len(symbols) < min_symbols:
        errors.append(f"only {len(symbols)} symbols (< {min_symbols} minimum)")
    if payload.get("symbol_count") != len(symbols):
        errors.append(f"symbol_count mismatch: {payload.get('symbol_count')} != {len(symbols)}")

    checked = 0
    for sym, entry in symbols.items():
        if not isinstance(entry, dict):
            errors.append(f"{sym}: entry is not an object")
            break
        for field in ("active_holders", "passive_holders", "total_holders", "bought", "new_entries", "sold", "sold_out"):
            val = entry.get(field)
            if not isinstance(val, int) or isinstance(val, bool) or val < 0:
                errors.append(f"{sym}: invalid {field}={val!r}")
                break
        else:
            if entry["total_holders"] != entry["active_holders"] + entry["passive_holders"]:
                errors.append(f"{sym}: total_holders invariant failed")
            if entry.get("net_buyers") != entry["bought"] - entry["sold"]:
                errors.append(f"{sym}: net_buyers invariant failed")
            if not isinstance(entry.get("history_3m"), list):
                errors.append(f"{sym}: history_3m is not a list")
            if not isinstance(entry.get("top_5_funds"), list) or len(entry["top_5_funds"]) > 5:
                errors.append(f"{sym}: top_5_funds invalid")
        checked += 1
        if len(errors) >= 5 or checked >= 2000:
            break
    return errors


def save_scheme_flows(
    path: Path,
    ledger: Mapping[str, Any],
    *,
    min_symbols: int = MIN_SYMBOLS_DEFAULT,
    allow_partial: bool = False,
) -> Tuple[bool, List[str]]:
    payload = finalize_payload(ledger, updated_ist=stamp(ist_now()))
    floor = 1 if allow_partial else min_symbols
    errors = validate_scheme_flows(payload, min_symbols=floor)
    if errors:
        return False, errors
    write_atomic(path, json.dumps(payload, separators=(",", ":"), sort_keys=True))
    return True, []


def build_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": BROWSER_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    return session


def fetch_stock_list(session: requests.Session, timeout: Tuple[int, int] = REQUEST_TIMEOUT) -> Dict[str, int]:
    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": HOLDINGS_PAGE,
    }
    resp = session.get(STOCK_LIST_URL, headers=headers, timeout=timeout)
    if resp.status_code != 200:
        raise SourceUnavailable(f"stock list HTTP {resp.status_code}")
    payload = resp.json()
    records = payload.get("stock_data_search") if isinstance(payload, dict) else None
    if not isinstance(records, list) or not records:
        raise SourceUnavailable("empty stock list")
    out: Dict[str, int] = {}
    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        sym = str(rec.get("stock_search") or "").rsplit("|", 1)[-1].strip().upper()
        if not sym or not SYMBOL_RE.match(sym) or sym in out:
            continue
        try:
            out[sym] = int(rec.get("fincode"))
        except (TypeError, ValueError):
            continue
    return dict(sorted(out.items()))


def fetch_detail(
    symbol: str,
    fincode: int,
    *,
    timeout: Tuple[int, int] = REQUEST_TIMEOUT,
    attempts: int = 3,
) -> Dict[str, Any] | None:
    page_url = STOCK_PAGE_URL.format(fincode=fincode)
    last_error = ""
    for attempt in range(1, max(1, attempts) + 1):
        time.sleep(random.uniform(*JITTER))
        session = build_session()
        try:
            page = session.get(page_url, timeout=timeout)
            if page.status_code in (404, 410):
                return None
            if page.status_code != 200:
                last_error = f"warm-up HTTP {page.status_code}"
                continue
            csrf = CSRF_RE.search(page.text or "")
            session.headers.update(
                {
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "X-Requested-With": "XMLHttpRequest",
                    "X-CSRF-Token": csrf.group(1) if csrf else "",
                    "Origin": BASE_URL,
                    "Referer": page_url,
                    "Connection": "close",
                }
            )
            time.sleep(random.uniform(*JITTER))
            resp = session.post(STOCK_DETAIL_URL, data={"fincode": fincode}, timeout=timeout)
        except requests.RequestException as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            continue
        finally:
            session.close()

        if resp.status_code in (404, 410, 204) or not resp.content:
            return None
        if resp.status_code == 200:
            try:
                data = resp.json()
                if isinstance(data, dict):
                    return data
            except ValueError as exc:
                last_error = f"invalid JSON: {exc}"
        else:
            last_error = f"detail HTTP {resp.status_code}"
        if attempt < attempts:
            cooldown = COOLDOWN_STEPS[min(attempt - 1, len(COOLDOWN_STEPS) - 1)]
            print(
                f"[mf-flows] {symbol}: {last_error}; cooling down {cooldown}s",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(cooldown)
    raise SourceUnavailable(f"{symbol}: {last_error or 'detail fetch failed'}")


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scrape monthly MF scheme-level flows into JSON")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="output JSON path")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="parallel workers")
    parser.add_argument("--attempts", type=int, default=2, help="retry attempts per stock")
    parser.add_argument("--min-symbols", type=int, default=MIN_SYMBOLS_DEFAULT, help="validation floor")
    parser.add_argument("--limit", type=int, default=None,
                        help="optional smoke-test override: only fetch first N symbols "
                             "(default: full universe, no cap)")
    parser.add_argument("--refresh", action="store_true", help="re-fetch symbols already in output")
    parser.add_argument("--retry-failed", action="store_true",
                        help="only retry symbols listed in the retry queue")
    parser.add_argument("--retry-queue", default=str(PROJECT_ROOT / "data" / "failed_symbols.json"),
                        help="path for the shared failed-symbol retry queue")
    parser.add_argument("--validate-only", action="store_true", help="validate existing JSON without network")
    args = parser.parse_args(list(argv) if argv is not None else None)

    out_path = Path(args.out)
    ledger = load_scheme_flows(out_path)
    if args.validate_only:
        payload = finalize_payload(ledger, updated_ist=ledger.get("updated_ist") or "")
        errs = validate_scheme_flows(payload, min_symbols=args.min_symbols)
        if errs:
            print(f"[mf-flows] FAIL: {'; '.join(errs)}", file=sys.stderr)
            return 1
        print(f"[mf-flows] PASS: {payload['symbol_count']} symbols, month={payload['month']}")
        return 0

    session = build_session()
    try:
        entries = fetch_stock_list(session)
    except (SourceUnavailable, requests.RequestException, ValueError) as exc:
        print(f"[mf-flows] WARNING: stock index unavailable ({exc}); preserving existing file", file=sys.stderr)
        return 0 if out_path.exists() else 1
    finally:
        session.close()

    pending = list(entries) if args.refresh else [s for s in entries if s not in ledger["symbols"]]
    if args.retry_failed:
        queued = set()
        try:
            raw_queue = json.loads(Path(args.retry_queue).read_text(encoding="utf-8"))
            queued = {
                str(symbol).upper()
                for symbol in ((raw_queue.get("symbols") or {}) if isinstance(raw_queue, dict) else {})
                if SYMBOL_RE.match(str(symbol).upper())
            }
        except (OSError, ValueError):
            queued = set()
        if queued:
            pending = [symbol for symbol in list(entries) if symbol in queued]
    if args.limit is not None and args.limit > 0:
        pending = pending[: args.limit]
    print(f"[mf-flows] fetching {len(pending)}/{len(entries)} symbols (workers={args.workers})", flush=True)

    lock = threading.Lock()
    state = {"done": 0, "ok": 0, "empty": 0, "failed": 0, "since_flush": 0}
    total = len(pending)

    def flush(note: str) -> None:
        ok, errs = save_scheme_flows(out_path, ledger, min_symbols=args.min_symbols, allow_partial=False)
        print(
            f"[mf-flows] {note} | {state['done']}/{total} done, ok={state['ok']}, "
            f"empty={state['empty']}, failed={state['failed']}, saved={ok}"
            + (f" ({errs[0]})" if errs and not ok else ""),
            flush=True,
        )

    def worker(chunk: Sequence[str]) -> None:
        for sym in chunk:
            try:
                detail = fetch_detail(sym, entries[sym], attempts=args.attempts)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    state["failed"] += 1
                    print(f"[mf-flows] {sym}: {exc}", file=sys.stderr, flush=True)
            else:
                extracted = extract_scheme_flows(detail) if detail else None
                with lock:
                    if extracted is not None:
                        merge_symbol_flow(ledger, sym, extracted)
                        state["ok"] += 1
                    else:
                        state["empty"] += 1
            with lock:
                state["done"] += 1
                state["since_flush"] += 1
                due = state["since_flush"] >= FLUSH_EVERY
                if due:
                    state["since_flush"] = 0
            if due:
                flush("progress")

    workers = max(1, args.workers)
    buckets = [pending[i::workers] for i in range(workers)]
    threads = [threading.Thread(target=worker, args=(b,)) for b in buckets if b]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    ok, errs = save_scheme_flows(out_path, ledger, min_symbols=args.min_symbols, allow_partial=False)
    if not ok:
        print(f"[mf-flows] WARNING: validation failed ({'; '.join(errs)}); existing file preserved", file=sys.stderr)
        return 0 if out_path.exists() else 1
    final = finalize_payload(ledger)
    print(f"[mf-flows] wrote {out_path} ({final['symbol_count']} symbols, month={final['month']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
