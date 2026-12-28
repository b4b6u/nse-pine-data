#!/usr/bin/env python3
"""Generate ``output/nse_circuit_limit.pine`` from NSE's official price-band CSV.

Data source (free, official, no API key):
    https://nsearchives.nseindia.com/content/equities/sec_list.csv

The CSV has the columns ``Symbol,Series,Security Name,Band,Remarks``.  NSE
publishes the applicable daily price band for every listed security there.

Guarantee: the existing ``output/nse_circuit_limit.pine`` is only replaced once
at least ``--min-symbols`` (default 1000) symbols have been parsed successfully,
and the replacement is written atomically, so a bad download can never destroy
a previously good file.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Sequence

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import symbol_universe  # noqa: E402

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

CSV_URL = "https://nsearchives.nseindia.com/content/equities/sec_list.csv"

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Order matters: it is the order the bands are tested in the Pine script and
# the order the rows are drawn in the on-chart table.
BANDS: tuple[str, ...] = ("2", "5", "10", "20", "No Band")

# Band -> Pine array variable name / label used in the generated script.
BAND_VARS = {
    "2": "CH_B2",
    "5": "CH_B5",
    "10": "CH_B10",
    "20": "CH_B20",
    "No Band": "CH_BNB",
}

BAND_LABELS = {"2": "2%", "5": "5%", "10": "10%", "20": "20%", "No Band": "No Band"}

# India Standard Time is a fixed +05:30 offset with no DST, so a plain
# ``timezone`` avoids depending on the Windows tz database (zoneinfo/tzdata).
IST = timezone(timedelta(hours=5, minutes=30), "IST")

MAX_CHUNK_CHARS = 2500  # hard cap for one Pine string literal
MIN_SYMBOLS_DEFAULT = 1000

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = PROJECT_ROOT / "output" / "nse_circuit_limit.pine"
DEFAULT_CACHE = PROJECT_ROOT / "data" / "circuits_cache.json"

# NSE symbols are upper-case alphanumerics plus a few punctuation marks
# (e.g. M&M).  Anything else is dropped so it can never break a Pine literal.
SYMBOL_RE = re.compile(r"^[A-Z0-9&.\-]{1,20}$")


# --------------------------------------------------------------------------- #
# Download + parse
# --------------------------------------------------------------------------- #


def fetch_sec_list_csv(
    url: str = CSV_URL,
    timeout: int = 60,
    retries: int = 3,
    retry_wait: float = 2.0,
) -> str:
    """Download ``sec_list.csv`` and return it decoded as text.

    A desktop browser ``User-Agent`` (plus the usual Accept headers) is required
    because the NSE archive host rejects the default ``python-requests`` agent.
    """
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "text/csv,text/plain,*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "keep-alive",
        "Referer": "https://www.nseindia.com/",
    }

    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            response = requests.get(url, headers=headers, timeout=timeout)
            if response.status_code != 200:
                raise RuntimeError(
                    f"HTTP {response.status_code} while downloading {url}"
                )
            if not response.content:
                raise RuntimeError("empty response body")
            # utf-8-sig strips a possible BOM from the NSE export.
            return response.content.decode("utf-8-sig", errors="replace")
        except Exception as exc:  # noqa: BLE001 - retried below
            last_error = exc
            if attempt < retries:
                time.sleep(retry_wait * attempt)

    raise RuntimeError(f"could not download {url}: {last_error}")


def normalise_band(raw: str | None) -> str:
    """Map a raw ``Band`` cell onto one of :data:`BANDS`."""
    value = (raw or "").strip()
    if value in ("2", "5", "10", "20"):
        return value
    return "No Band"


def parse_sec_list(csv_text: str) -> Dict[str, List[str]]:
    """Parse the CSV text into ``{band: [sorted symbols]}``.

    The result always contains every key from :data:`BANDS`, even when empty.
    """
    reader = csv.DictReader(io.StringIO(csv_text))
    if reader.fieldnames is None:
        raise ValueError("CSV has no header row")

    # Be forgiving about header spelling/case.
    lookup = {name.strip().lower(): name for name in reader.fieldnames if name}
    if "symbol" not in lookup or "band" not in lookup:
        raise ValueError(
            f"unexpected CSV header {reader.fieldnames!r}; "
            "expected columns Symbol,Series,Security Name,Band,Remarks"
        )

    sym_key = lookup["symbol"]
    band_key = lookup["band"]

    bands: Dict[str, set[str]] = {band: set() for band in BANDS}
    for row in reader:
        symbol = (row.get(sym_key) or "").strip().upper()
        if not symbol or not SYMBOL_RE.match(symbol):
            continue
        bands[normalise_band(row.get(band_key))].add(symbol)

    return {band: sorted(bands[band]) for band in BANDS}


def merge_bands_with_universe(
    bands: Mapping[str, Sequence[str]],
    *,
    previous_symbols: Mapping[str, str] | None = None,
    extra_symbols: Sequence[str] = (),
    master_symbols: Sequence[str] = (),
    obv_symbols: Sequence[str] = (),
) -> Dict[str, List[str]]:
    """Never drop historical tickers; add new IPOs/OBV/historical symbols.

    Previously cached symbols keep the band they already had.  Any symbol from
    the NSE master lists, other pillar caches or OBV files that is not in the
    current ``sec_list.csv`` is added as ``No Band`` so it is still covered.
    """
    merged: Dict[str, set[str]] = {band: set(bands.get(band, ())) for band in BANDS}
    label_to_band = {label: band for band, label in BAND_LABELS.items()}
    for symbol, label in (previous_symbols or {}).items():
        norm = str(symbol).strip().upper()
        if not norm or not SYMBOL_RE.match(norm):
            continue
        if any(norm in merged[band] for band in BANDS):
            continue
        band = label_to_band.get(str(label), "No Band")
        merged[band].add(norm)
    for symbol in list(extra_symbols) + list(master_symbols) + list(obv_symbols):
        norm = str(symbol).strip().upper()
        if not norm or not SYMBOL_RE.match(norm):
            continue
        if any(norm in merged[band] for band in BANDS):
            continue
        merged["No Band"].add(norm)
    return {band: sorted(merged[band]) for band in BANDS}


def build_chunks(symbols: Sequence[str], limit: int = MAX_CHUNK_CHARS) -> List[str]:
    """Pack ``symbols`` into comma-delimited strings of at most ``limit`` chars.

    TradingView compiles far faster and far more safely when a long list lives in
    a handful of medium-sized string literals instead of thousands of branches.
    """
    chunks: List[str] = []
    current: List[str] = []
    current_len = 0

    for symbol in symbols:
        extra = len(symbol) + (1 if current else 0)
        if current and current_len + extra > limit:
            chunks.append(",".join(current))
            current = [symbol]
            current_len = len(symbol)
        else:
            current.append(symbol)
            current_len += extra

    if current:
        chunks.append(",".join(current))
    assert all(len(chunk) <= limit for chunk in chunks), "chunk exceeds the cap"
    return chunks


# --------------------------------------------------------------------------- #
# Pine rendering
# --------------------------------------------------------------------------- #

PINE_HEADER = """\
//@version=6
// ==========================================================================
// NSE CIRCUIT LIMITS (DAILY PRICE BANDS) - AUTO GENERATED, DO NOT EDIT
// --------------------------------------------------------------------------
// Source    : {source}
// Generated : {generated}
// Symbols   : {total} (band 2%={n2}, 5%={n5}, 10%={n10}, 20%={n20}, none={nnb})
// Rebuild   : python scripts/gen_circuits.py
//
// How it works: every symbol is stored in a handful of comma-delimited string
// chunks (max {limit} characters each) grouped by price band.  in_chunks()
// scans those chunks, so the script stays tiny and compiles almost instantly
// instead of branching over thousands of hard-coded ifs.
// ==========================================================================
indicator("NSE Circuit Limits (Price Band)", shorttitle="NSE Circuit Band", overlay=true, max_lines_count=0, max_labels_count=0, max_boxes_count=0)
"""

PINE_BODY = """
// ----------------------------- Inputs -------------------------------------
grpTbl = "Table"
posIn = input.string("Bottom right", "Table position", options=["Top right", "Middle right", "Bottom right", "Top left", "Middle left", "Bottom left", "Top center", "Middle center", "Bottom center"], group=grpTbl)
sizeIn = input.string("Small", "Text size", options=["Tiny", "Small", "Normal", "Large"], group=grpTbl)
showHeader = input.bool(false, "Show header banner", group=grpTbl)
showBreakdown = input.bool(false, "Show band breakdown counts", group=grpTbl)

grpStyle = "Style"
bgIn = input.color(color.new(#131722, 12), "Panel background", group=grpStyle)
hdIn = input.color(color.new(#2962FF, 20), "Header background", group=grpStyle)
txIn = input.color(#E8EAED, "Text colour", group=grpStyle)

grpCol = "Band colours"
colB2 = input.color(#F23645, "2% band", group=grpCol)
colB5 = input.color(#FF9800, "5% band", group=grpCol)
colB10 = input.color(#FDD835, "10% band", group=grpCol)
colB20 = input.color(#26A69A, "20% band", group=grpCol)
colBNB = input.color(#787B86, "No band", group=grpCol)

grpSym = "Symbol"
symIn = input.string("", "Symbol override", tooltip="Leave blank to use the chart symbol", group=grpSym)

// --------------------------- Constants ------------------------------------
UPDATED_IST = "{updated_ist}"
N2 = {n2}
N5 = {n5}
N10 = {n10}
N20 = {n20}
NNB = {nnb}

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

// ------------------- Symbol -> circuit band lookup data -------------------
{data_block}

// in_chunks(): exact membership test inside the chunked string lists.
// Both the haystack and the needle are wrapped in commas, so "TCS" can never
// match a longer symbol such as "TCSX".
in_chunks(array<string> chunks, string needle) =>
    bool hit = false
    int n = array.size(chunks)
    if n > 0
        for i = 0 to n - 1
            if not hit
                if str.contains("," + array.get(chunks, i) + ",", "," + needle + ",")
                    hit := true
    hit

// ------------------------ Current symbol / band ---------------------------
chartSym = str.upper(str.replace(str.replace(syminfo.ticker, ".NS", ""), "NSE:", ""))
overrideSym = str.upper(str.trim(symIn))
sym = overrideSym != "" ? overrideSym : chartSym

bandTxt = in_chunks(CH_B2, sym) ? "2%" : in_chunks(CH_B5, sym) ? "5%" : in_chunks(CH_B10, sym) ? "10%" : in_chunks(CH_B20, sym) ? "20%" : in_chunks(CH_BNB, sym) ? "No Band" : "Not listed"
bandCol = bandTxt == "2%" ? colB2 : bandTxt == "5%" ? colB5 : bandTxt == "10%" ? colB10 : bandTxt == "20%" ? colB20 : bandTxt == "No Band" ? colBNB : txIn

// --------------- Table: rows are positioned dynamically --------------------
// The header banner and the per-band breakdown are optional, so every row index
// is derived from the toggles.  That way switching a row off leaves NO blank
// gap: the default table is exactly three rows (Symbol / Circuit band / Updated)
// and an unrendered cell is never reserved at the top or the bottom.
hdrRows = showHeader ? 1 : 0
brkRows = showBreakdown ? 5 : 0
nRows = hdrRows + 3 + brkRows

var table info = table.new(tblPos, 2, math.max(nRows, 1), bgcolor=bgIn)

if barstate.islast
    int rSym = hdrRows
    int rBand = hdrRows + 1
    int rTime = hdrRows + 2

    if showHeader
        table.cell(info, 0, 0, "NSE CIRCUIT LIMIT", text_color=color.white, text_size=tblSize, bgcolor=hdIn, text_halign=text.align_left)
        table.merge_cells(info, 0, 0, 1, 0)

    table.cell(info, 0, rSym, "Symbol", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(info, 1, rSym, sym, text_color=color.white, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)

    table.cell(info, 0, rBand, "Circuit band", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(info, 1, rBand, bandTxt, text_color=color.white, text_size=tblSize, bgcolor=color.new(bandCol, 20), text_halign=text.align_right)

    table.cell(info, 0, rTime, "Updated (IST)", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(info, 1, rTime, UPDATED_IST, text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)

    if showBreakdown
        int r0 = rTime + 1
        table.cell(info, 0, r0 + 0, "2% band", text_color=colB2, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(info, 1, r0 + 0, str.tostring(N2) + " syms", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
        table.cell(info, 0, r0 + 1, "5% band", text_color=colB5, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(info, 1, r0 + 1, str.tostring(N5) + " syms", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
        table.cell(info, 0, r0 + 2, "10% band", text_color=colB10, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(info, 1, r0 + 2, str.tostring(N10) + " syms", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
        table.cell(info, 0, r0 + 3, "20% band", text_color=colB20, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(info, 1, r0 + 3, str.tostring(N20) + " syms", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
        table.cell(info, 0, r0 + 4, "No band", text_color=colBNB, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(info, 1, r0 + 4, str.tostring(NNB) + " syms", text_color=txIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
"""


def _data_block(chunks: Mapping[str, Sequence[str]], limit: int) -> str:
    """Emit one ``var array<string>`` declaration per price band."""
    out: List[str] = []
    for band in BANDS:
        var = BAND_VARS[band]
        band_chunks = list(chunks.get(band, []))
        out.append(
            f"// ---- Band {BAND_LABELS[band]} : "
            f"{len(band_chunks)} chunk(s), max {limit} chars each ----"
        )
        if not band_chunks:
            out.append(f"var array<string> {var} = array.new<string>()")
            out.append("")
            continue
        out.append(f"var array<string> {var} = array.from(")
        for index, chunk in enumerate(band_chunks):
            suffix = ")" if index == len(band_chunks) - 1 else ","
            out.append(f'     "{chunk}"{suffix}')
        out.append("")
    return "\n".join(out).rstrip()


def render_pine(
    bands: Mapping[str, Sequence[str]],
    chunks: Mapping[str, Sequence[str]],
    generated_ist: datetime,
    source: str = CSV_URL,
    limit: int = MAX_CHUNK_CHARS,
) -> str:
    """Render the complete Pine Script v6 source for the circuit-limit table."""
    counts = {band: len(bands.get(band, [])) for band in BANDS}
    total = sum(counts.values())
    generated = generated_ist.astimezone(IST).strftime("%d-%b-%Y %H:%M IST")

    header = PINE_HEADER.format(
        source=source,
        generated=generated,
        total=total,
        n2=counts["2"],
        n5=counts["5"],
        n10=counts["10"],
        n20=counts["20"],
        nnb=counts["No Band"],
        limit=limit,
    )
    body = PINE_BODY.format(
        updated_ist=generated,
        n2=counts["2"],
        n5=counts["5"],
        n10=counts["10"],
        n20=counts["20"],
        nnb=counts["No Band"],
        total=total,
        data_block=_data_block(chunks, limit),
    )
    return header + body


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #


def write_atomic(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically (never leaves a half-written file)."""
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


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def resolve_cache_path(cache_arg: str | None, out_path: Path) -> Path:
    """Where the circuits cache goes: explicit ``--cache`` wins; the default
    ``output/*.pine`` location maps to the sibling ``data/`` tree, and any
    other output path keeps its cache beside it (keeps tests hermetic)."""
    if cache_arg:
        return Path(cache_arg)
    if out_path.parent.name == "output":
        return out_path.parent.parent / "data" / "circuits_cache.json"
    return out_path.parent / "circuits_cache.json"


def write_circuits_cache(path: Path, bands: Mapping, generated_ist: datetime) -> None:
    """Persist ``{updated_ist, counts, symbols}`` deterministically (sorted)."""
    symbols: Dict[str, str] = {}
    counts: Dict[str, int] = {}
    for band in BANDS:
        members = sorted(bands.get(band, []))
        counts[BAND_LABELS[band]] = len(members)
        for symbol in members:
            symbols[symbol] = BAND_LABELS[band]
    payload = {
        "updated_ist": generated_ist.astimezone(IST).strftime("%d-%b-%Y %H:%M IST"),
        "counts": counts,
        "symbols": {symbol: symbols[symbol] for symbol in sorted(symbols)},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(path, json.dumps(payload, indent=1, sort_keys=True) + "\n")


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate output/nse_circuit_limit.pine from NSE sec_list.csv"
    )
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="output .pine path")
    parser.add_argument(
        "--cache",
        default=None,
        help="circuits cache JSON path (default: data/circuits_cache.json "
        "next to the output tree, or beside --out elsewhere)",
    )
    parser.add_argument("--url", default=CSV_URL, help="CSV source URL")
    parser.add_argument(
        "--refresh-if-stale",
        action="store_true",
        help="accepted for workflow/menu uniformity; circuits always fetch live",
    )
    parser.add_argument(
        "--force-latest",
        action="store_true",
        help="alias for --refresh-if-stale",
    )
    parser.add_argument(
        "--no-combined",
        action="store_true",
        help="do not rebuild output/nse_all_in_one.pine afterwards "
        "(default: rebuilt automatically when writing the default output)",
    )
    parser.add_argument(
        "--discover-universe",
        action="store_true",
        help="force live NSE master + IPO + OBV universe discovery "
        "(automatic for the default output path)",
    )
    parser.add_argument("--timeout", type=int, default=60, help="HTTP timeout (s)")
    parser.add_argument(
        "--min-symbols",
        type=int,
        default=MIN_SYMBOLS_DEFAULT,
        help="refuse to overwrite the output unless this many symbols parsed",
    )
    parser.add_argument(
        "--chunk-size", type=int, default=MAX_CHUNK_CHARS, help="max chars per chunk"
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    out_path = Path(args.out)
    print(f"[circuits] downloading {args.url}")
    try:
        csv_text = fetch_sec_list_csv(url=args.url, timeout=args.timeout)
    except Exception as exc:  # noqa: BLE001 - reported to the user
        print(f"[circuits] ERROR: {exc}", file=sys.stderr)
        print(
            f"[circuits] FAILED       keeping existing output untouched: {out_path}",
            file=sys.stderr,
        )
        return 2

    try:
        bands = parse_sec_list(csv_text)
    except Exception as exc:  # noqa: BLE001
        print(f"[circuits] ERROR: cannot parse CSV: {exc}", file=sys.stderr)
        print(
            f"[circuits] FAILED       keeping existing output untouched: {out_path}",
            file=sys.stderr,
        )
        return 2

    cache_path = resolve_cache_path(args.cache, out_path)
    production_discovery = (
        args.discover_universe or Path(out_path).resolve() == DEFAULT_OUT.resolve()
    )
    if production_discovery:
        previous: Dict[str, str] = {}
        try:
            old_payload = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(old_payload, Mapping) and isinstance(old_payload.get("symbols"), Mapping):
                previous = {
                    str(symbol): str(label)
                    for symbol, label in old_payload["symbols"].items()
                }
        except (OSError, ValueError):
            previous = {}
        master = None
        try:
            master = symbol_universe.fetch_nse_master(
                timeout=(8, max(int(args.timeout), 30))
            )
            print(
                f"[circuits] NSE master lists: {len(master['symbols'])} symbols, "
                f"{len(master['recent_ipos'])} recent IPOs"
            )
        except Exception as exc:  # noqa: BLE001 - discovery is best effort
            print(f"[circuits] WARNING: NSE master discovery failed ({exc})", file=sys.stderr)
        universe = symbol_universe.discover_universe(master=master)
        before = sum(len(bands[band]) for band in BANDS)
        bands = merge_bands_with_universe(
            bands,
            previous_symbols=previous,
            extra_symbols=universe["symbols"],
        )
        after = sum(len(bands[band]) for band in BANDS)
        counts = universe.get("counts") or {}
        print(
            "[circuits] universe: "
            f"nse={counts.get('nse_master', 0)}, "
            f"ipos={counts.get('recent_ipos', 0)}, "
            f"obv={counts.get('obv', 0)}, "
            f"union={counts.get('union', 0)} "
            f"(symbols {before} -> {after})"
        )
        try:
            symbol_universe.save_universe_manifest(universe)
        except OSError as exc:
            print(f"[circuits] WARNING: cannot write universe manifest: {exc}", file=sys.stderr)

    chunks = {band: build_chunks(bands[band], args.chunk_size) for band in BANDS}

    # Compile-size safety net: no emitted string literal may exceed the cap.
    oversized = [
        (band, len(chunk))
        for band in BANDS
        for chunk in chunks[band]
        if len(chunk) > args.chunk_size
    ]
    if oversized:
        print(f"[circuits] ERROR: oversized chunks {oversized}", file=sys.stderr)
        return 1

    total = sum(len(bands[band]) for band in BANDS)
    print(
        "[circuits] parsed "
        + ", ".join(f"{BAND_LABELS[b]}={len(bands[b])}" for b in BANDS)
        + f"  (total {total})"
    )

    if total < args.min_symbols:
        print(
            f"[circuits] GUARD TRIPPED: only {total} symbols parsed, "
            f"need >= {args.min_symbols}.",
            file=sys.stderr,
        )
        print(
            f"[circuits] FAILED       keeping existing output untouched: {out_path}",
            file=sys.stderr,
        )
        return 1

    generated = datetime.now(IST)
    pine = render_pine(
        bands=bands,
        chunks=chunks,
        generated_ist=generated,
        source=args.url,
        limit=args.chunk_size,
    )
    write_atomic(out_path, pine)

    try:
        write_circuits_cache(cache_path, bands, generated)
        print(f"[circuits] wrote cache {cache_path} ({total} symbols)")
    except OSError as exc:  # noqa: BLE001 - cache is a convenience, Pine is the artefact
        print(f"[circuits] WARNING: cannot write cache {cache_path}: {exc}", file=sys.stderr)

    print(f"[circuits] wrote {out_path}  ({len(pine):,} chars)")
    for band in BANDS:
        print(
            f"[circuits]   band {BAND_LABELS[band]:>7}: "
            f"{len(bands[band]):>4} symbols in {len(chunks[band]):>2} chunk(s)"
        )

    # Keep the All-in-One bundle in lock-step with the fresh cache so a
    # standalone circuits refresh can never leave stale outputs behind.
    if not args.no_combined and out_path == DEFAULT_OUT:
        try:
            import gen_combined

            gen_combined.rebuild_after_refresh(circuits_cache=cache_path)
        except Exception as exc:  # noqa: BLE001
            print(f"[circuits] WARNING: All-in-One auto-rebuild skipped: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
