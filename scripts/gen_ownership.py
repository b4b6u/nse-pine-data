#!/usr/bin/env python3
"""Generate ``output/nse_fund_ownership.pine`` from NSE's official quarterly
shareholding-pattern filings.

Data source (free, official, no API key, no scraping of paid APIs):

1. ``https://www.nseindia.com/api/corporate-share-holdings-master?index=equities``
   lists every shareholding filing for the current quarter (symbol, company
   name, quarter end date, XBRL link, promoter % and public %).
2. Each filing's XBRL instance document (official SEBI/NSE taxonomy) carries the
   full category breakdown, including foreign institutions (FII/FPI) and
   domestic institutions (DII/MF).

NSE blocks plain scripts, so the session warms up the homepage first to collect
its anti-bot cookies and sends the usual browser headers.

Safety: on HTTP 403 / timeout / garbage payload the script logs a warning and
exits cleanly *without touching* an existing ``output/nse_fund_ownership.pine``.
Parsed fundamentals are cached in ``data/shp_cache.json`` so a re-run only
downloads the filings that actually changed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple
from xml.etree import ElementTree as ET

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import symbol_universe  # noqa: E402

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

NSE_HOME = "https://www.nseindia.com/"
MASTER_URL = "https://www.nseindia.com/api/corporate-share-holdings-master?index=equities"
SHAREHOLDING_PAGE = (
    "https://www.nseindia.com/companies-listing/corporate-filings-shareholding-pattern"
)

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DOCUMENT_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Cache-Control": "max-age=0",
}

API_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": SHAREHOLDING_PAGE,
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}

BLOCKED_STATUS = {401, 403, 405, 429, 503}

# XBRL taxonomy member -> the four numbers we care about.
PROMOTER_MEMBERS = ("ShareholdingOfPromoterAndPromoterGroupMember",)
PUBLIC_MEMBERS = ("PublicShareholdingMember",)

# Foreign institutions: aggregate first, then the individual FPI buckets.
FII_AGGREGATE = ("InstitutionsForeignMember",)
FII_PARTS = (
    "InstitutionsForeignPortfolioInvestorCategoryOneMember",
    "InstitutionsForeignPortfolioInvestorCategoryTwoMember",
    "OtherInstitutionsForeignMember",
    "ForeignDirectInvestmentMember",
    "ForeignVentureCapitalInvestorsMember",
)

# Domestic institutions: aggregate first, then the individual buckets.
DII_AGGREGATE = ("InstitutionsDomesticMember",)
DII_PARTS = (
    "MutualFundsOrUTIMember",
    "InsuranceCompaniesMember",
    "ProvidentFundsOrPensionFundsMember",
    "BanksMember",
    "NBFCsRegisteredWithRBIMember",
    "AlternativeInvestmentFundsMember",
    "SovereignWealthFundsDomesticMember",
    "OtherFinancialInstitutionsMember",
    "OtherInstitutionsDomesticMember",
    "AssetReconstructionCompaniesMember",
)

FACT_TAG = "ShareholdingAsAPercentageOfTotalNumberOfShares"
CATEGORY_AXIS = "CategoryOfShareholdersAxis"

IST = timezone(timedelta(hours=5, minutes=30), "IST")

MAX_CHUNK_CHARS = 2500
MIN_SYMBOLS_DEFAULT = 500

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = PROJECT_ROOT / "output" / "nse_fund_ownership.pine"
DEFAULT_CACHE = PROJECT_ROOT / "data" / "shp_cache.json"

SYMBOL_RE = re.compile(r"^[A-Z0-9&.\-]{1,20}$")


class SourceUnavailable(RuntimeError):
    """NSE refused the request (403/timeout/HTML instead of JSON)."""


# --------------------------------------------------------------------------- #
# Session / download
# --------------------------------------------------------------------------- #


def build_session(timeout: int = 45) -> requests.Session:
    """Create a browser-like session and warm up NSE's anti-bot cookies."""
    session = requests.Session()
    session.headers.update(DOCUMENT_HEADERS)
    try:
        # The cookie warmup is best effort: the JSON endpoints often answer even
        # when the HTML shell returns 403, and vice versa.
        session.get(NSE_HOME, timeout=timeout)
    except requests.RequestException:
        pass
    session.headers.update(API_HEADERS)
    return session


def fetch_master(session: requests.Session, timeout: int = 90) -> List[dict]:
    """Fetch the quarterly shareholding filing index as a list of records."""
    try:
        response = session.get(MASTER_URL, timeout=timeout)
    except requests.RequestException as exc:
        raise SourceUnavailable(f"network error: {exc}") from exc

    if response.status_code in BLOCKED_STATUS:
        raise SourceUnavailable(f"HTTP {response.status_code} (NSE blocked the request)")
    if response.status_code != 200:
        raise SourceUnavailable(f"HTTP {response.status_code}")

    content_type = (response.headers.get("content-type") or "").lower()
    if "json" not in content_type and response.text.lstrip()[:1] not in "[{":
        raise SourceUnavailable(
            f"unexpected content-type {content_type!r} (NSE returned HTML, not JSON)"
        )

    try:
        payload = response.json()
    except ValueError as exc:
        raise SourceUnavailable(f"invalid JSON: {exc}") from exc

    if isinstance(payload, dict):
        payload = payload.get("data") or []
    if not isinstance(payload, list) or not payload:
        raise SourceUnavailable("empty shareholding payload")
    return payload


_thread_local = threading.local()


def _archive_session() -> requests.Session:
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": BROWSER_UA,
                "Accept": "*/*",
                "Accept-Language": "en-US,en;q=0.9",
                "Connection": "keep-alive",
            }
        )
        _thread_local.session = session
    return session


class FilingGone(RuntimeError):
    """The filing is permanently unavailable (HTTP 400/404/410).

    This is *not* throttling: it must never be counted towards the "NSE is
    blocking us" ratio, otherwise a handful of dead links would make a healthy
    run look like a blocked one.
    """


class PoliteFetcher:
    """Rate-limited, backoff-aware HTTP client for the NSE archive host.

    ``nsearchives.nseindia.com`` answers 403 once a burst gets too aggressive and
    then re-opens after a short cooldown.  Rather than hammering it, this class

    * spaces request starts at ``1 / rate`` seconds,
    * on a 403/429/503 pauses *every* worker for a growing cooldown,
    * halves the request rate after each block (and keeps the reduced rate),
    * retries the failed document instead of dropping it.

    A full refresh therefore completes in minutes at worst, and the on-disk cache
    means later runs only fetch filings NSE actually republished.
    """

    def __init__(
        self,
        rate: float = 8.0,
        timeout: int = 60,
        attempts: int = 5,
        cooldown: float = 15.0,
        max_cooldown: float = 90.0,
        min_rate: float = 1.0,
    ) -> None:
        self.rate = max(rate, min_rate)
        self.min_rate = min_rate
        self.timeout = timeout
        self.attempts = max(1, attempts)
        self.cooldown = cooldown
        self.max_cooldown = max_cooldown

        self._lock = threading.Lock()
        self._interval = 1.0 / self.rate
        self._next_at = 0.0
        self._blocked_until = 0.0
        self.blocks = 0

    # -- internals --------------------------------------------------------- #

    def _wait_turn(self) -> None:
        """Block until this worker is allowed to start a request."""
        while True:
            with self._lock:
                now = time.monotonic()
                if now < self._blocked_until:
                    delay = self._blocked_until - now
                elif now < self._next_at:
                    delay = self._next_at - now
                else:
                    self._next_at = now + self._interval
                    return
            time.sleep(min(delay, 5.0))

    def _register_block(self) -> None:
        """Pause all workers and permanently slow the crawl down."""
        with self._lock:
            self.blocks += 1
            pause = min(self.cooldown * self.blocks, self.max_cooldown)
            self._blocked_until = time.monotonic() + pause
            self.rate = max(self.rate / 2.0, self.min_rate)
            self._interval = 1.0 / self.rate
            print(
                f"[ownership]   NSE throttled the crawl -> pausing {pause:.0f}s "
                f"and dropping to {self.rate:.1f} req/s",
                file=sys.stderr,
            )

    # -- public API -------------------------------------------------------- #

    def fetch(self, url: str) -> bytes:
        last_error = ""
        for attempt in range(1, self.attempts + 1):
            self._wait_turn()
            try:
                response = _archive_session().get(url, timeout=self.timeout)
            except requests.RequestException as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                time.sleep(min(2.0 * attempt, 10.0))
                continue

            if response.status_code == 200:
                return response.content

            last_error = f"HTTP {response.status_code}"
            if response.status_code in BLOCKED_STATUS:
                self._register_block()
                continue
            if response.status_code in (400, 404, 410):
                # The filing genuinely is not there; retrying will not help.
                raise FilingGone(last_error)
            time.sleep(min(2.0 * attempt, 10.0))
        raise RuntimeError(last_error or "download failed")


_limiter_lock = threading.Lock()
_limiter: "PoliteFetcher | None" = None


def configure_fetch(rate: float = 8.0, timeout: int = 60, attempts: int = 5) -> None:
    """(Re)create the shared polite fetcher used by :func:`fetch_xbrl`."""
    global _limiter
    with _limiter_lock:
        _limiter = PoliteFetcher(rate=rate, timeout=timeout, attempts=attempts)


def get_fetcher(timeout: int = 60) -> "PoliteFetcher":
    global _limiter
    with _limiter_lock:
        if _limiter is None:
            _limiter = PoliteFetcher(timeout=timeout)
        return _limiter


def fetch_xbrl(url: str, timeout: int = 60) -> bytes:
    """Download one filing's XBRL instance document (politely, with retries)."""
    return get_fetcher(timeout).fetch(url)


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


def _to_float(value) -> float | None:
    try:
        if value is None:
            return None
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def extract_shareholding(raw: bytes | str) -> Dict[str, float]:
    """Parse an XBRL instance document into ``{taxonomy member: percent}``."""
    root = ET.fromstring(raw)

    context_member: Dict[str, str] = {}
    for context in root.iter("{http://www.xbrl.org/2003/instance}context"):
        member = None
        for explicit in context.iter("{http://xbrl.org/2006/xbrldi}explicitMember"):
            if (explicit.get("dimension") or "").endswith(CATEGORY_AXIS):
                member = (explicit.text or "").split(":")[-1].strip()
        if member:
            context_member[context.get("id")] = member

    facts: Dict[str, float] = {}
    for element in root.iter():
        if element.tag.split("}")[-1] != FACT_TAG:
            continue
        member = context_member.get(element.get("contextRef"))
        if not member or member in facts:
            continue
        value = _to_float(element.text)
        if value is None:
            continue
        facts[member] = round(value * 100.0, 2)
    return facts


def _pick(facts: Mapping[str, float], aggregate: Sequence[str], parts: Sequence[str]) -> float | None:
    """Return the aggregate member if present, else the sum of its parts."""
    for name in aggregate:
        if name in facts:
            return facts[name]
    present = [facts[name] for name in parts if name in facts]
    if present:
        return round(sum(present), 2)
    return None


def parse_master(records: Iterable[dict]) -> Dict[str, dict]:
    """Reduce raw filing records to the newest filing per symbol."""
    parsed: Dict[str, dict] = {}
    for record in records:
        symbol = str(record.get("symbol") or "").strip().upper()
        if not symbol or not SYMBOL_RE.match(symbol):
            continue

        raw_date = str(record.get("date") or "").strip()
        try:
            filed = datetime.strptime(raw_date, "%d-%b-%Y").date()
        except ValueError:
            continue

        previous = parsed.get(symbol)
        if previous is not None:
            same_period = previous["filed_on"] == filed
            newer_id = str(record.get("recordId") or "") > str(previous.get("record_id") or "")
            if filed < previous["filed_on"] or (same_period and not newer_id):
                continue

        parsed[symbol] = {
            "symbol": symbol,
            "name": str(record.get("name") or "").strip(),
            "filed_on": filed,
            "record_id": str(record.get("recordId") or ""),
            "xbrl": str(record.get("xbrl") or "").strip(),
            "promoter": _to_float(record.get("pr_and_prgrp")),
            "public": _to_float(record.get("public_val")),
        }
    return parsed


def quarter_label(entries: Mapping[str, dict]) -> str:
    """Human label for the dominant filing quarter (e.g. ``30-Sep-2026``)."""
    if not entries:
        return "n/a"
    counts = Counter(entry["filed_on"] for entry in entries.values())
    most_common = counts.most_common(1)[0][0]
    return most_common.strftime("%d-%b-%Y")


# --------------------------------------------------------------------------- #
# Cache
# --------------------------------------------------------------------------- #


def load_cache(path: Path) -> Dict[str, dict]:
    try:
        with Path(path).open("r", encoding="utf-8") as stream:
            data = json.load(stream)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cache(path: Path, cache: Mapping[str, dict]) -> None:
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, tmp_name = tempfile.mkstemp(
            prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
        )
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(cache, stream, separators=(",", ":"), sort_keys=True)
        os.replace(tmp_name, path)
    except OSError as exc:
        print(f"[ownership] WARNING: cannot write cache {path}: {exc}", file=sys.stderr)


def apply_universe_placeholders(
    cache: dict,
    *,
    entries: Mapping[str, dict],
    out_path: Path = DEFAULT_OUT,
    force: bool = False,
    timeout: int = 60,
    project_root: Path = PROJECT_ROOT,
    master: Mapping | None = None,
) -> Dict[str, object]:
    """Keep every active NSE + IPO + historical + OBV symbol in ``shp_cache``.

    Symbols without a filing yet get a null placeholder so the cache records the
    full universe while the Pine/output renderers skip placeholder rows.  Existing
    historical entries are never dropped.
    """
    production = bool(force) or Path(out_path).resolve() == DEFAULT_OUT.resolve()
    master_payload = master
    if production and master_payload is None:
        try:
            master_payload = symbol_universe.fetch_nse_master(
                timeout=(8, max(int(timeout), 30))
            )
            print(
                f"[ownership] NSE master lists: {len(master_payload['symbols'])} symbols, "
                f"{len(master_payload['recent_ipos'])} recent IPOs"
            )
        except Exception as exc:  # noqa: BLE001 - best effort discovery
            master_payload = None
            print(
                f"[ownership] WARNING: NSE master discovery failed ({exc}); "
                "reusing cached universe",
                file=sys.stderr,
            )
    existing = None
    if not production:
        existing = {"shp": set(cache.keys()) | set(entries.keys())}
    universe = symbol_universe.discover_universe(
        master=master_payload,
        project_root=project_root,
        existing=existing,
    )
    union = (
        set(universe["symbols"])
        | {str(s).upper() for s in cache.keys()}
        | {str(s).upper() for s in entries.keys()}
    )
    added = 0
    for symbol in sorted(union):
        norm = str(symbol).strip().upper()
        if not norm or not SYMBOL_RE.match(norm) or norm in cache:
            continue
        cache[norm] = {
            "u": "",
            "q": "",
            "p": None,
            "f": None,
            "d": None,
            "b": None,
            "status": "pending",
        }
        added += 1
    if production:
        try:
            symbol_universe.save_universe_manifest(universe)
        except OSError as exc:
            print(f"[ownership] WARNING: cannot write universe manifest: {exc}", file=sys.stderr)
        counts = universe.get("counts") or {}
        print(
            "[ownership] universe: "
            f"nse={counts.get('nse_master', 0)}, "
            f"ipos={counts.get('recent_ipos', 0)}, "
            f"obv={counts.get('obv', 0)}, "
            f"union={counts.get('union', 0)} "
            f"(+{added} pending placeholder(s))"
        )
    return universe


# --------------------------------------------------------------------------- #
# Data assembly
# --------------------------------------------------------------------------- #


def build_rows(
    entries: Mapping[str, dict],
    cache: Mapping[str, dict],
    refresh: bool = False,
    workers: int = 8,
    timeout: int = 60,
) -> Tuple[List[Tuple[str, int, int, int]], int, int, int]:
    """Resolve Promoter/FII/DII for every symbol.

    Returns ``(rows, attempted, transient, dead)`` where each row is
    ``(symbol, promoter_tenths, fii_tenths, dii_tenths)`` and ``-1`` marks an
    unknown value.  ``attempted`` counts filings actually downloaded this run,
    ``transient`` counts throttling/timeout failures (a sign NSE is blocking us)
    and ``dead`` counts permanently missing filings (HTTP 404), which say nothing
    about our request rate.  The XBRL cache is keyed by URL, so a filing is
    fetched only once (or again when NSE publishes a new revision).
    """
    results: Dict[str, dict] = {}
    pending: List[dict] = []

    for symbol, entry in entries.items():
        cached = cache.get(symbol)
        if (
            not refresh
            and isinstance(cached, dict)
            and cached.get("u") == entry["xbrl"]
            and isinstance(cached.get("p"), (int, float))
        ):
            results[symbol] = cached
        elif entry["xbrl"]:
            pending.append(entry)

    def work(entry: dict) -> Tuple[str, dict | None, str]:
        try:
            raw = fetch_xbrl(entry["xbrl"], timeout=timeout)
        except FilingGone:
            return entry["symbol"], None, "dead"
        except Exception:  # noqa: BLE001 - throttling, timeout, connection reset
            return entry["symbol"], None, "transient"

        try:
            facts = extract_shareholding(raw)
        except Exception:  # noqa: BLE001 - a malformed filing is permanently bad
            return entry["symbol"], None, "dead"

        promoter = _pick(facts, PROMOTER_MEMBERS, ())
        fii = _pick(facts, FII_AGGREGATE, FII_PARTS)
        dii = _pick(facts, DII_AGGREGATE, DII_PARTS)
        public = _pick(facts, PUBLIC_MEMBERS, ())

        # Professional-managed companies legitimately have no promoter
        # category at all; fall back to the filing index in that case.
        if promoter is None:
            promoter = entry["promoter"]
        if public is None:
            public = entry["public"]

        return entry["symbol"], {
            "u": entry["xbrl"],
            "q": entry["filed_on"].strftime("%d-%b-%Y"),
            "p": promoter,
            "f": fii,
            "d": dii,
            "b": public,
        }, "ok"

    transient = 0
    dead = 0
    if pending:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            for symbol, payload, status in pool.map(work, pending):
                if payload is None:
                    if status == "dead":
                        dead += 1
                    else:
                        transient += 1
                else:
                    results[symbol] = payload
                    cache[symbol] = payload

    rows: List[Tuple[str, int, int, int]] = []
    for symbol in sorted(results):
        payload = results[symbol]
        promoter = payload.get("p")
        if promoter is None:
            continue
        fii = payload.get("f")
        dii = payload.get("d")
        rows.append(
            (
                symbol,
                int(round(float(promoter) * 10)),
                -1 if fii is None else int(round(float(fii) * 10)),
                -1 if dii is None else int(round(float(dii) * 10)),
            )
        )
    return rows, len(pending), transient, dead


def build_payload_chunks(
    rows: Sequence[Tuple[str, int, int, int]], limit: int = MAX_CHUNK_CHARS
) -> List[str]:
    """Pack ``SYM,p,f,d`` tokens into ``;``-joined strings of <= ``limit`` chars."""
    chunks: List[str] = []
    current: List[str] = []
    current_len = 0
    for symbol, promoter, fii, dii in rows:
        token = f"{symbol},{promoter},{fii},{dii}"
        extra = len(token) + (1 if current else 0)
        if current and current_len + extra > limit:
            chunks.append(";".join(current))
            current = [token]
            current_len = len(token)
        else:
            current.append(token)
            current_len += extra
    if current:
        chunks.append(";".join(current))
    return chunks


# --------------------------------------------------------------------------- #
# Pine rendering
# --------------------------------------------------------------------------- #

PINE_HEADER = """\
//@version=6
// ==========================================================================
// NSE FUND OWNERSHIP (QUARTERLY SHAREHOLDING PATTERN) - AUTO GENERATED
// --------------------------------------------------------------------------
// Source    : {source}
// Quarter   : {quarter}  (latest quarterly filing per symbol)
// Generated : {generated}
// Symbols   : {total} with promoter data
// Rebuild   : python scripts/gen_ownership.py
//
// The data block stores one compact record per symbol: "SYM,promoter,fii,dii"
// with the percentages kept as tenths of a percent (-1 = not reported), packed
// into ;-joined strings of at most {limit} characters.  read_own()/own_field()
// decode the record for the symbol on the chart.
// ==========================================================================
indicator("NSE Fund Ownership (Shareholding Pattern)", shorttitle="NSE Ownership", overlay=true, max_lines_count=0, max_labels_count=0, max_boxes_count=0)
"""

PINE_BODY = """
// ----------------------------- Inputs -------------------------------------
grpTbl = "Table"
posIn = input.string("Bottom right", "Table position", options=["Top right", "Middle right", "Bottom right", "Top left", "Middle left", "Bottom left", "Top center", "Middle center", "Bottom center"], group=grpTbl)
sizeIn = input.string("Small", "Text size", options=["Tiny", "Small", "Normal", "Large"], group=grpTbl)

grpStyle = "Style"
bgIn = input.color(color.new(#131722, 12), "Panel background", group=grpStyle)
hdIn = input.color(color.new(#2962FF, 20), "Header background", group=grpStyle)
txIn = input.color(#E8EAED, "Text colour", group=grpStyle)
goodIn = input.color(#26A69A, "Positive tint", group=grpStyle)
warnIn = input.color(#FF9800, "Neutral tint", group=grpStyle)

grpSym = "Symbol"
symIn = input.string("", "Symbol override", tooltip="Leave blank to use the chart symbol", group=grpSym)

// --------------------------- Constants ------------------------------------
AS_OF = "{quarter}"
GENERATED_IST = "{generated}"

// --------------------- Table position / text size -------------------------
tblPos = switch posIn
    "Top right" => position.top_right
    "Middle right" => position.middle_right
    "Top left" => position.top_left
    "Middle left" => position.middle_left
    "Bottom left" => position.bottom_left
    "Top center" => position.top_center
    "Middle center" => position.middle_center
    "Bottom center" => position.bottom_center
    => position.bottom_right

tblSize = switch sizeIn
    "Tiny" => size.tiny
    "Normal" => size.normal
    "Large" => size.large
    => size.small

// -------------------- Per-symbol shareholding data ------------------------
{data_block}

// read_own(): locate the compact record for one symbol.
read_own(array<string> chunks, string sym) =>
    string payload = ""
    int n = array.size(chunks)
    if n > 0
        for i = 0 to n - 1
            if str.length(payload) == 0
                string[] tokens = str.split(array.get(chunks, i), ";")
                for j = 0 to array.size(tokens) - 1
                    string token = array.get(tokens, j)
                    if str.startswith(token, sym + ",")
                        payload := str.substring(token, str.length(sym) + 1, str.length(token))
    payload

// own_field(): decode one tenths-of-a-percent field (index 0=promoter, 1=FII, 2=DII).
own_field(string payload, int index) =>
    float result = na
    if str.length(payload) > 0
        string[] parts = str.split(payload, ",")
        if array.size(parts) > index
            float raw = str.tonumber(array.get(parts, index))
            if not na(raw) and raw >= 0
                result := raw / 10.0
    result

pct_txt(float value) =>
    na(value) ? "n/a" : str.tostring(value, "#.0") + "%"

// ------------------------ Current symbol / data ---------------------------
chartSym = str.upper(str.replace(str.replace(syminfo.ticker, ".NS", ""), "NSE:", ""))
overrideSym = str.upper(str.trim(symIn))
sym = overrideSym != "" ? overrideSym : chartSym

var string ownRaw = read_own(OW_CHUNKS, sym)
var float ownPromoter = own_field(ownRaw, 0)
var float ownFii = own_field(ownRaw, 1)
var float ownDii = own_field(ownRaw, 2)

ownPublic = na(ownPromoter) ? na : 100.0 - ownPromoter
ownOther = (na(ownPublic) or na(ownFii) or na(ownDii)) ? na : ownPublic - ownFii - ownDii

promoterCol = na(ownPromoter) ? txIn : ownPromoter >= 50 ? goodIn : warnIn

// ------------------------------- Table ------------------------------------
var table info = table.new(tblPos, 2, 9, bgcolor=bgIn)

if barstate.islast
    table.cell(info, 0, 0, "NSE FUND OWNERSHIP", text_color=color.white, text_size=tblSize, bgcolor=hdIn, text_halign=text.align_left)
    table.merge_cells(info, 0, 0, 1, 0)

    table.cell(info, 0, 1, "Symbol", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(info, 1, 1, sym, text_color=color.white, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)

    table.cell(info, 0, 2, "Quarter", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(info, 1, 2, AS_OF, text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)

    table.cell(info, 0, 3, "Promoter", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(info, 1, 3, pct_txt(ownPromoter), text_color=promoterCol, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)

    table.cell(info, 0, 4, "FII / FPI", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(info, 1, 4, pct_txt(ownFii), text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)

    table.cell(info, 0, 5, "DII / MF", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(info, 1, 5, pct_txt(ownDii), text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)

    table.cell(info, 0, 6, "Public", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(info, 1, 6, pct_txt(ownPublic), text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)

    table.cell(info, 0, 7, "Other public", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(info, 1, 7, pct_txt(ownOther), text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)

    table.cell(info, 0, 8, "Updated (IST)", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(info, 1, 8, GENERATED_IST, text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
"""


def _data_block(chunks: Sequence[str], limit: int) -> str:
    if not chunks:
        return "var array<string> OW_CHUNKS = array.new<string>()"
    lines = [
        f"// {len(chunks)} chunk(s), max {limit} chars each",
        "var array<string> OW_CHUNKS = array.from(",
    ]
    for index, chunk in enumerate(chunks):
        suffix = ")" if index == len(chunks) - 1 else ","
        lines.append(f'     "{chunk}"{suffix}')
    return "\n".join(lines)


def render_pine(
    rows: Sequence[Tuple[str, int, int, int]],
    quarter: str,
    generated_ist: datetime,
    source: str = MASTER_URL,
    limit: int = MAX_CHUNK_CHARS,
) -> str:
    """Render the complete Pine Script v6 source for the ownership table."""
    chunks = build_payload_chunks(rows, limit)
    generated = generated_ist.astimezone(IST).strftime("%d-%b-%Y %H:%M IST")
    header = PINE_HEADER.format(
        source=source,
        quarter=quarter,
        generated=generated,
        total=len(rows),
        limit=limit,
    )
    body = PINE_BODY.format(
        quarter=quarter,
        generated=generated,
        total=len(rows),
        data_block=_data_block(chunks, limit),
    )
    return header + body


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #


def write_atomic(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically."""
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
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _keep_existing(out_path: Path, reason: str) -> int:
    """Log a warning, preserve the existing output, and exit cleanly."""
    exists = out_path.exists()
    print(f"[ownership] WARNING: {reason}", file=sys.stderr)
    if exists:
        print(
            f"[ownership] SKIPPED       existing file preserved unchanged "
            f"({out_path.stat().st_size:,} bytes): {out_path}",
            file=sys.stderr,
        )
        return 0
    print(
        f"[ownership] FAILED        no existing output to fall back on: {out_path}",
        file=sys.stderr,
    )
    return 1


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate output/nse_fund_ownership.pine from NSE shareholding filings"
    )
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="output .pine path")
    parser.add_argument("--cache", default=str(DEFAULT_CACHE), help="cache JSON path")
    parser.add_argument(
        "--no-combined",
        action="store_true",
        help="do not rebuild output/nse_all_in_one.pine afterwards "
        "(default: rebuilt automatically when writing the default output)",
    )
    parser.add_argument("--timeout", type=int, default=60, help="HTTP timeout (s)")
    parser.add_argument("--workers", type=int, default=6, help="parallel downloads")
    parser.add_argument(
        "--rate",
        type=float,
        default=8.0,
        help="max XBRL requests/second (auto-halves when NSE throttles)",
    )
    parser.add_argument(
        "--attempts", type=int, default=5, help="download attempts per filing"
    )
    parser.add_argument(
        "--limit", type=int, default=None,
        help="optional smoke-test override: only process the first N symbols "
        "(default: full universe, no cap)",
    )
    parser.add_argument(
        "--discover-universe",
        action="store_true",
        help="force live NSE master + IPO + OBV universe discovery "
        "(automatic for the default output path)",
    )
    parser.add_argument("--refresh", action="store_true", help="ignore the XBRL cache")
    parser.add_argument(
        "--refresh-if-stale",
        action="store_true",
        help="probe the filing index for a newer quarter and refresh only when newer",
    )
    parser.add_argument(
        "--force-latest",
        action="store_true",
        help="alias for --refresh-if-stale",
    )
    parser.add_argument(
        "--min-symbols",
        type=int,
        default=MIN_SYMBOLS_DEFAULT,
        help="refuse to overwrite the output below this many symbols",
    )
    parser.add_argument(
        "--chunk-size", type=int, default=MAX_CHUNK_CHARS, help="max chars per chunk"
    )
    parser.add_argument(
        "--master-attempts",
        type=int,
        default=3,
        help="how many times to retry the NSE filing index before giving up",
    )
    parser.add_argument(
        "--master-wait",
        type=float,
        default=20.0,
        help="seconds to wait between filing-index retries (grows linearly)",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    out_path = Path(args.out)
    cache_path = Path(args.cache)

    configure_fetch(rate=args.rate, timeout=args.timeout, attempts=args.attempts)

    print("[ownership] warming up an NSE browser session ...")
    session = build_session(timeout=min(args.timeout, 45))

    # NSE's anti-bot layer intermittently answers 403; a short retry with a fresh
    # warm-up usually gets through.  If it never does, the existing output file
    # is preserved and we exit cleanly.
    records: List[dict] | None = None
    last_error: Exception | None = None
    for attempt in range(1, max(1, args.master_attempts) + 1):
        print(f"[ownership] fetching {MASTER_URL} (attempt {attempt})")
        try:
            records = fetch_master(session, timeout=max(args.timeout, 30))
            break
        except SourceUnavailable as exc:
            last_error = exc
            session.close()
            if attempt < args.master_attempts:
                wait = min(args.master_wait * attempt, 60.0)
                print(
                    f"[ownership] WARNING: NSE refused the filing index ({exc}); "
                    f"retrying in {wait:.0f}s",
                    file=sys.stderr,
                )
                time.sleep(wait)
                session = build_session(timeout=min(args.timeout, 45))

    if records is None:
        session.close()
        return _keep_existing(out_path, f"NSE unavailable: {last_error}")

    entries = parse_master(records)
    print(f"[ownership] filing index: {len(records)} records, {len(entries)} symbols")

    if args.limit is not None and args.limit > 0:
        keep = sorted(entries)[: args.limit]
        entries = {symbol: entries[symbol] for symbol in keep}
        print(f"[ownership] --limit applied: only {len(entries)} symbols")

    if len(entries) < args.min_symbols:
        session.close()
        return _keep_existing(
            out_path,
            f"only {len(entries)} symbols in the filing index "
            f"(need >= {args.min_symbols}); NSE may be serving a partial/blocked page",
        )

    cache = load_cache(cache_path)
    latest_quarter = quarter_label(entries)
    cached_quarters = sorted(
        {str(entry.get("q")) for entry in cache.values() if isinstance(entry, dict) and entry.get("q")},
        key=lambda label: datetime.strptime(label, "%d-%b-%Y") if label else datetime.min,
    )
    cached_latest = cached_quarters[-1] if cached_quarters else ""
    if args.refresh_if_stale or args.force_latest:
        print(
            f"[ownership] freshness probe: upstream={latest_quarter or 'unknown'} "
            f"cache={cached_latest or 'none'}",
            flush=True,
        )
        if latest_quarter and latest_quarter != cached_latest:
            try:
                newer = datetime.strptime(latest_quarter, "%d-%b-%Y") > datetime.strptime(
                    cached_latest or "01-Jan-1900", "%d-%b-%Y"
                )
            except ValueError:
                newer = True
            if newer:
                print(
                    f"[ownership] newer quarter {latest_quarter} detected; "
                    "ignoring the stale XBRL cache",
                    flush=True,
                )
                args.refresh = True
    apply_universe_placeholders(
        cache,
        entries=entries,
        out_path=out_path,
        force=args.discover_universe,
        timeout=args.timeout,
    )
    print(
        f"[ownership] resolving promoter / FII / DII "
        f"(cache: {len(cache)} symbols, workers: {args.workers}, "
        f"{args.rate:.1f} req/s) ..."
    )
    started = time.time()
    rows, attempted, transient, dead = build_rows(
        entries,
        cache,
        refresh=args.refresh,
        workers=args.workers,
        timeout=args.timeout,
    )
    elapsed = time.time() - started

    # Only *throttling* failures mean NSE is pushing back.  Missing filings
    # (HTTP 404) are permanent and must not be mistaken for a block, otherwise a
    # healthy run that re-checks a dozen dead links would look like a failure.
    if attempted and transient / attempted > 0.6:
        session.close()
        return _keep_existing(
            out_path,
            f"{transient}/{attempted} XBRL filings failed to download "
            f"after {elapsed:.0f}s ({get_fetcher().blocks} throttle pause(s)); "
            "NSE is rate-limiting this IP - re-run in a few minutes, the cache "
            "keeps everything that already succeeded",
        )

    print(
        f"[ownership] parsed {len(rows)} symbols in {elapsed:.0f}s "
        f"({attempted} downloaded, {transient + dead} unavailable"
        + (f" ({dead} dead link(s))" if dead else "")
        + f", {len(entries) - attempted} already cached"
        + (f", {get_fetcher().blocks} throttle pause(s)" if get_fetcher().blocks else "")
        + ")"
    )

    if len(rows) < args.min_symbols:
        session.close()
        return _keep_existing(
            out_path,
            f"only {len(rows)} usable symbols parsed (need >= {args.min_symbols})",
        )

    quarter = latest_quarter or quarter_label(entries)
    pine = render_pine(
        rows=rows,
        quarter=quarter,
        generated_ist=datetime.now(IST),
        limit=args.chunk_size,
    )

    oversized = [
        len(chunk) for chunk in build_payload_chunks(rows, args.chunk_size)
        if len(chunk) > args.chunk_size
    ]
    if oversized:
        session.close()
        print(f"[ownership] ERROR: oversized chunks {oversized}", file=sys.stderr)
        return 1

    write_atomic(out_path, pine)
    save_cache(cache_path, cache)
    session.close()

    known = sum(1 for _, p, _, _ in rows if p >= 0)
    unknown_fii = sum(1 for _, _, f, _ in rows if f < 0)
    unknown_dii = sum(1 for _, _, _, d in rows if d < 0)
    print(f"[ownership] wrote {out_path}  ({len(pine):,} chars)")
    print(f"[ownership]   quarter          : {quarter}")
    print(f"[ownership]   symbols          : {len(rows)} (promoter known: {known})")
    print(f"[ownership]   FII missing      : {unknown_fii}")
    print(f"[ownership]   DII missing      : {unknown_dii}")
    print(f"[ownership]   cache            : {cache_path}")

    # Keep the All-in-One bundle in lock-step with the fresh cache so a
    # standalone ownership refresh can never leave stale outputs behind.
    if not args.no_combined and out_path == DEFAULT_OUT:
        try:
            import gen_combined

            gen_combined.rebuild_after_refresh(shp_cache=cache_path)
        except Exception as exc:  # noqa: BLE001
            print(f"[ownership] WARNING: All-in-One auto-rebuild skipped: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
