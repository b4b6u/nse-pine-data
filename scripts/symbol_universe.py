#!/usr/bin/env python3
"""Shared NSE symbol discovery and universe union for all three data pillars.

The three generators (MF scheme counts, shareholding ownership, circuit limits)
must cover the *full* active NSE universe plus fresh IPOs/listings, every
historical ticker already present in any local cache/ledger, and any local OBV
strategy symbols.  This module centralises that discovery so no pipeline carries
its own ~1,800-symbol cap.

Sources:
* NSE official master lists (all fetched with a browser User-Agent, best effort):
    - ``sec_list.csv``          (main board symbols with price bands)
    - ``EQUITY_L.csv``          (all listed equity securities, incl. new IPOs)
    - ``SME_EQUITY_L.csv``      (NSE Emerge SME listings)
* Existing keys in ``data/mf_history.json``, ``data/shp_cache.json`` and
  ``data/circuits_cache.json`` (never dropped).
* Local OBV strategy symbol files (``data/obv_symbols.{txt,json,csv}``, the
  ``OBV_SYMBOLS_FILE`` / ``OBV_SYMBOLS`` env vars, and ``*obv*`` list files in
  the local project or a read-only ``D:\\Saaras patterns`` checkout).

No network call is required for the pure union helpers, which keeps unit tests
hermetic.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Set

import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent

SYMBOL_RE = re.compile(r"^[A-Z0-9&.\-]{1,20}$")
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
IST = timezone(timedelta(hours=5, minutes=30), "IST")

NSE_MASTER_URLS: Dict[str, str] = {
    "sec_list": "https://nsearchives.nseindia.com/content/equities/sec_list.csv",
    "equity_l": "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv",
    "sme_equity_l": (
        "https://nsearchives.nseindia.com/emerge/corporates/content/SME_EQUITY_L.csv"
    ),
}
REQUEST_TIMEOUT = (8, 30)
RETRY_BACKOFF = (2.0, 4.0, 8.0)
MIN_MASTER_SYMBOLS = 500
RECENT_IPO_DAYS = 365

DEFAULT_SARASDESK_ROOT = Path("D:/Saaras patterns")
OBV_DATA_FILES = ("obv_symbols.txt", "obv_symbols.json", "obv_symbols.csv")

_IGNORED_TOKENS = frozenset(
    {"SYMBOL", "SYMBOLS", "NSE", "NIFTY", "BANKNIFTY", "TICKER", "TICKERS", "NAME"}
)


class UniverseUnavailable(RuntimeError):
    """No NSE master list could be downloaded or parsed."""


def ist_now() -> datetime:
    return datetime.now(IST)


def stamp(value: datetime | None = None) -> str:
    return (value or ist_now()).astimezone(IST).strftime("%d-%b-%Y %H:%M IST")


# --------------------------------------------------------------------------- #
# CSV / list parsing
# --------------------------------------------------------------------------- #


def parse_symbol_csv(text: str) -> Set[str]:
    """Extract valid NSE symbols from any master CSV with a SYMBOL column."""
    symbols: Set[str] = set()
    if not text or not text.strip():
        return symbols
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return symbols
    lookup = {
        str(name).strip().upper(): name
        for name in reader.fieldnames
        if name is not None
    }
    key = lookup.get("SYMBOL") or lookup.get("SYMBOLS") or lookup.get("TICKER")
    if key is None:
        return symbols
    for row in reader:
        raw = row.get(key)
        symbol = str(raw or "").strip().upper()
        if symbol and symbol not in _IGNORED_TOKENS and SYMBOL_RE.match(symbol):
            symbols.add(symbol)
    return symbols


def _parse_listing_date(raw: str | None) -> date | None:
    text = str(raw or "").strip()
    if not text:
        return None
    for fmt in ("%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d", "%d-%b-%y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def parse_equity_list(text: str) -> Dict[str, date | None]:
    """Parse ``EQUITY_L`` / SME list into ``{symbol: listing date or None}``."""
    listings: Dict[str, date | None] = {}
    if not text or not text.strip():
        return listings
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return listings
    lookup = {
        str(name).strip().upper(): name
        for name in reader.fieldnames
        if name is not None
    }
    sym_key = lookup.get("SYMBOL") or lookup.get("SYMBOLS")
    date_key = lookup.get("DATE OF LISTING") or lookup.get("DATE_OF_LISTING")
    if sym_key is None:
        return listings
    for row in reader:
        symbol = str(row.get(sym_key) or "").strip().upper()
        if not symbol or symbol in _IGNORED_TOKENS or not SYMBOL_RE.match(symbol):
            continue
        listing = _parse_listing_date(row.get(date_key)) if date_key else None
        previous = listings.get(symbol)
        if symbol not in listings or (listing and (previous is None or listing > previous)):
            listings[symbol] = listing
    return listings


def recent_ipos(
    listings: Mapping[str, date | None],
    *,
    days: int = RECENT_IPO_DAYS,
    today: date | None = None,
) -> List[str]:
    cutoff = (today or datetime.now(IST).date()) - timedelta(days=days)
    found = [
        symbol
        for symbol, listed in listings.items()
        if listed is not None and listed >= cutoff
    ]
    return sorted(found)


def parse_obv_payload(text: str, *, suffix: str = ".txt") -> Set[str]:
    """Extract symbols from an OBV watchlist file (txt/csv/json)."""
    symbols: Set[str] = set()
    if not text or not text.strip():
        return symbols
    if suffix == ".json":
        try:
            payload: Any = json.loads(text)
        except ValueError:
            return symbols
        items: Iterable[Any]
        if isinstance(payload, Mapping):
            inner = payload.get("symbols") if "symbols" in payload else payload
            if isinstance(inner, Mapping):
                items = list(inner.keys())
            elif isinstance(inner, list):
                items = inner
            else:
                items = []
        elif isinstance(payload, list):
            items = payload
        else:
            items = []
        for item in items:
            symbol = str(item or "").strip().upper()
            if symbol and symbol not in _IGNORED_TOKENS and SYMBOL_RE.match(symbol):
                symbols.add(symbol)
        return symbols

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        for token in re.split(r"[\s,;|]+", stripped):
            symbol = token.strip().strip('"').upper()
            if symbol and symbol not in _IGNORED_TOKENS and SYMBOL_RE.match(symbol):
                symbols.add(symbol)
    return symbols


# --------------------------------------------------------------------------- #
# Local OBV symbol discovery
# --------------------------------------------------------------------------- #


def _read_obv_file(path: Path) -> Set[str]:
    try:
        if not path.is_file():
            return set()
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return set()
    return parse_obv_payload(text, suffix=path.suffix.lower())


def discover_obv_symbols(
    *,
    project_root: Path | str = PROJECT_ROOT,
    sarasdesk_root: Path | str | None = None,
    extra_paths: Sequence[Path | str] = (),
) -> List[str]:
    """Find local OBV strategy symbols (best effort, read-only, never raises)."""
    root = Path(project_root)
    found: Set[str] = set()

    env_symbols = os.environ.get("OBV_SYMBOLS", "")
    if env_symbols.strip():
        found |= parse_obv_payload(env_symbols.replace(",", "\n"), suffix=".txt")

    env_file = os.environ.get("OBV_SYMBOLS_FILE", "").strip()
    candidates: List[Path] = []
    if env_file:
        candidates.append(Path(env_file))
    for name in OBV_DATA_FILES:
        candidates.append(root / "data" / name)
        candidates.append(root / name)
    for extra in extra_paths:
        candidates.append(Path(extra))

    if sarasdesk_root is None:
        saras_env = os.environ.get("SARASDESK_ROOT", "").strip()
        if saras_env:
            sarasdesk_root = Path(saras_env)
        elif DEFAULT_SARASDESK_ROOT.exists():
            sarasdesk_root = DEFAULT_SARASDESK_ROOT
    if sarasdesk_root is not None:
        saras_root = Path(sarasdesk_root)
        for directory in (saras_root, saras_root / "data"):
            try:
                if not directory.is_dir():
                    continue
                for path in directory.iterdir():
                    if path.is_file() and "obv" in path.name.lower() and path.suffix.lower() in {
                        ".txt",
                        ".json",
                        ".csv",
                    }:
                        candidates.append(path)
            except OSError:
                continue

    seen: Set[Path] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        if resolved in seen:
            continue
        seen.add(resolved)
        found |= _read_obv_file(candidate)
    return sorted(found)


# --------------------------------------------------------------------------- #
# NSE master download
# --------------------------------------------------------------------------- #


def _fetch_text(
    session: requests.Session,
    url: str,
    *,
    timeout: tuple[int, int] | int = REQUEST_TIMEOUT,
    retries: int = 3,
) -> str:
    last_error = ""
    for attempt in range(1, max(1, retries) + 1):
        try:
            response = session.get(
                url,
                headers={"Accept": "text/csv,text/plain,*/*"},
                timeout=timeout,
            )
            if response.status_code == 200 and response.content:
                return response.content.decode("utf-8-sig", errors="replace")
            last_error = f"HTTP {response.status_code}"
        except requests.RequestException as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        if attempt < retries:
            time.sleep(RETRY_BACKOFF[min(attempt - 1, len(RETRY_BACKOFF) - 1)])
    raise UniverseUnavailable(f"{url}: {last_error or 'download failed'}")


def fetch_nse_master(
    *,
    urls: Mapping[str, str] = NSE_MASTER_URLS,
    timeout: tuple[int, int] | int = REQUEST_TIMEOUT,
    retries: int = 3,
    session: requests.Session | None = None,
) -> Dict[str, Any]:
    """Download and merge the NSE master lists.

    Individual list failures are tolerated as long as at least one list yields a
    plausible number of symbols; the returned ``errors`` map records any miss.
    """
    own_session = session is None
    http = session or requests.Session()
    if own_session:
        http.headers.update({"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"})
    try:
        raw: Dict[str, str] = {}
        errors: Dict[str, str] = {}
        for name, url in urls.items():
            try:
                raw[name] = _fetch_text(http, url, timeout=timeout, retries=retries)
            except UniverseUnavailable as exc:
                errors[name] = str(exc)
    finally:
        if own_session:
            http.close()

    by_source: Dict[str, List[str]] = {}
    listings: Dict[str, date | None] = {}
    for name, text in raw.items():
        symbols = parse_symbol_csv(text)
        by_source[name] = sorted(symbols)
        if name in ("equity_l", "sme_equity_l"):
            for symbol, listed in parse_equity_list(text).items():
                previous = listings.get(symbol)
                if symbol not in listings or (listed and (previous is None or listed > previous)):
                    listings[symbol] = listed
        else:
            for symbol in symbols:
                listings.setdefault(symbol, None)

    union: Set[str] = set()
    for members in by_source.values():
        union.update(members)
    if len(union) < MIN_MASTER_SYMBOLS:
        detail = "; ".join(f"{k}: {v}" for k, v in errors.items()) or "no symbols parsed"
        raise UniverseUnavailable(
            f"only {len(union)} NSE master symbols parsed ({detail})"
        )

    today = datetime.now(IST).date()
    ipos = recent_ipos(listings, today=today)
    return {
        "sources": by_source,
        "symbols": sorted(union),
        "listings": {
            symbol: listed.isoformat() if listed else None
            for symbol, listed in sorted(listings.items())
        },
        "recent_ipos": ipos,
        "errors": errors,
        "generated_ist": stamp(),
    }


def fetch_nse_master_symbols(
    *,
    timeout: tuple[int, int] | int = REQUEST_TIMEOUT,
    retries: int = 3,
) -> List[str]:
    return list(fetch_nse_master(timeout=timeout, retries=retries)["symbols"])


# --------------------------------------------------------------------------- #
# Existing cache keys + universe union
# --------------------------------------------------------------------------- #


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def load_existing_keys(project_root: Path | str = PROJECT_ROOT) -> Dict[str, Set[str]]:
    """Every ticker already stored in any local pillar file."""
    root = Path(project_root)
    mf: Set[str] = set()
    shp: Set[str] = set()
    circuits: Set[str] = set()

    history = _load_json(root / "data" / "mf_history.json")
    if isinstance(history, Mapping):
        for key in ("symbols",):
            raw = history.get(key)
            if isinstance(raw, Mapping):
                mf.update(str(s).upper() for s in raw.keys() if SYMBOL_RE.match(str(s).upper()))
        for key in ("unheld", "sec_symbols", "obv_symbols", "ipo_symbols"):
            raw = history.get(key)
            if isinstance(raw, list):
                mf.update(str(s).upper() for s in raw if SYMBOL_RE.match(str(s).upper()))

    legacy = _load_json(root / "data" / "mf_count_cache.json")
    if isinstance(legacy, Mapping):
        mf.update(str(s).upper() for s in legacy.keys() if SYMBOL_RE.match(str(s).upper()))

    shp_raw = _load_json(root / "data" / "shp_cache.json")
    if isinstance(shp_raw, Mapping):
        for symbol in shp_raw.keys():
            norm = str(symbol).strip().upper()
            if SYMBOL_RE.match(norm):
                shp.add(norm)

    circuits_raw = _load_json(root / "data" / "circuits_cache.json")
    if isinstance(circuits_raw, Mapping):
        symbols = circuits_raw.get("symbols")
        if isinstance(symbols, Mapping):
            for symbol in symbols.keys():
                norm = str(symbol).strip().upper()
                if SYMBOL_RE.match(norm):
                    circuits.add(norm)

    return {
        "mf_history": mf,
        "shp": shp,
        "circuits": circuits,
        "all": mf | shp | circuits,
    }


def discover_universe(
    *,
    master: Mapping[str, Any] | None = None,
    project_root: Path | str = PROJECT_ROOT,
    obv_symbols: Sequence[str] | None = None,
    existing: Mapping[str, Iterable[str]] | None = None,
) -> Dict[str, Any]:
    """Build the full union of NSE master + existing caches + OBV symbols."""
    existing_keys = load_existing_keys(project_root) if existing is None else {
        str(key): {str(s).upper() for s in values if SYMBOL_RE.match(str(s).upper())}
        for key, values in existing.items()
    }
    existing_all: Set[str] = set()
    for values in existing_keys.values():
        existing_all |= set(values)

    nse = {
        str(s).strip().upper()
        for s in ((master or {}).get("symbols") or [])
        if SYMBOL_RE.match(str(s).strip().upper())
    }
    obv = {
        str(s).strip().upper()
        for s in (obv_symbols if obv_symbols is not None else discover_obv_symbols(project_root=project_root))
        if SYMBOL_RE.match(str(s).strip().upper())
    }
    union = nse | existing_all | obv
    ipo_list = {
        str(s).strip().upper()
        for s in ((master or {}).get("recent_ipos") or [])
        if SYMBOL_RE.match(str(s).strip().upper())
    }
    new_vs_existing = union - existing_all
    return {
        "nse_master": sorted(nse),
        "existing": {key: sorted(values) for key, values in existing_keys.items()},
        "obv_symbols": sorted(obv),
        "recent_ipos": sorted(ipo_list),
        "new_symbols": sorted(new_vs_existing),
        "symbols": sorted(union),
        "counts": {
            "nse_master": len(nse),
            "existing_mf": len(existing_keys.get("mf_history", set())),
            "existing_shp": len(existing_keys.get("shp", set())),
            "existing_circuits": len(existing_keys.get("circuits", set())),
            "obv": len(obv),
            "recent_ipos": len(ipo_list),
            "new_symbols": len(new_vs_existing),
            "union": len(union),
        },
        "errors": dict((master or {}).get("errors") or {}),
        "generated_ist": stamp(),
    }


def save_universe_manifest(
    universe: Mapping[str, Any],
    path: Path | str | None = None,
) -> Path:
    """Persist the discovery manifest atomically (audit trail for IPOs/OBV)."""
    target = Path(path) if path is not None else PROJECT_ROOT / "data" / "universe_cache.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_ist": universe.get("generated_ist") or stamp(),
        "counts": dict(universe.get("counts") or {}),
        "recent_ipos": list(universe.get("recent_ipos") or []),
        "obv_symbols": list(universe.get("obv_symbols") or []),
        "new_symbols": list(universe.get("new_symbols") or []),
        "nse_master": list(universe.get("nse_master") or []),
        "symbols": list(universe.get("symbols") or []),
        "errors": dict(universe.get("errors") or {}),
    }
    import tempfile

    handle, tmp_name = tempfile.mkstemp(
        prefix=target.name + ".", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(payload, separators=(",", ":"), sort_keys=True))
        os.replace(tmp_name, target)
    except BaseException:
        try:
            Path(tmp_name).unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


__all__ = [
    "MIN_MASTER_SYMBOLS",
    "NSE_MASTER_URLS",
    "SYMBOL_RE",
    "UniverseUnavailable",
    "discover_obv_symbols",
    "discover_universe",
    "fetch_nse_master",
    "fetch_nse_master_symbols",
    "load_existing_keys",
    "parse_equity_list",
    "parse_obv_payload",
    "parse_symbol_csv",
    "recent_ipos",
    "save_universe_manifest",
    "stamp",
]
