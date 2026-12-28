#!/usr/bin/env python3
"""Build the All-in-One Pine Script v6 indicator from local caches only.

Zero network scraping: circuits come from ``data/circuits_cache.json`` (or,
failing that, are parsed back out of ``output/nse_circuit_limit.pine``), MF
scheme counts from the rolling ledger ``data/mf_history.json``, and fund
ownership from the XBRL cache ``data/shp_cache.json``.

The bundled script embeds the Circuits band universe (~3,648 NSE symbols)
and derives MF "valid NSE equity" membership from it, so the standalone MF
script's separate unheld-ticker list (~20k chars) is not duplicated.

All embedded data chunks live inside small lookup functions
(``f_cir_partN`` / ``f_mf_partN`` / ``f_own_partN``, <= 6 chunks each) and all
table rendering lives in ``f_render*`` functions, keeping the global main
body tiny (TradingView CE10295 guard).

Usage::

    python scripts/gen_combined.py [--out output/nse_all_in_one.pine]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gen_circuits  # noqa: E402
import gen_mf_count  # noqa: E402
import gen_ownership  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = PROJECT_ROOT / "output" / "nse_all_in_one.pine"
DEFAULT_CIRCUITS_CACHE = PROJECT_ROOT / "data" / "circuits_cache.json"
DEFAULT_CIRCUITS_PINE = PROJECT_ROOT / "output" / "nse_circuit_limit.pine"
DEFAULT_MF_HISTORY = PROJECT_ROOT / "data" / "mf_history.json"
DEFAULT_SHP_CACHE = PROJECT_ROOT / "data" / "shp_cache.json"

MAX_PINE_CHARS = 150_000
MAX_CHUNK_CHARS = 2_500
CHUNKS_PER_FUNCTION = 6

BAND_ORDER = ("2%", "5%", "10%", "20%", "No Band")
# Standalone circuit-limit Pine variable names (for the fallback parser).
STANDALONE_BAND_VARS = {
    "CH_B2": "2%",
    "CH_B5": "5%",
    "CH_B10": "10%",
    "CH_B20": "20%",
    "CH_BNB": "No Band",
}


# --------------------------------------------------------------------------- #
# Offline loaders
# --------------------------------------------------------------------------- #


def load_circuits(cache_path: Path, pine_path: Path) -> Tuple[Dict[str, List[str]], str]:
    """Return ``({band_label: [symbols]}, updated_ist)`` with zero network.

    Prefers ``data/circuits_cache.json``; falls back to parsing the band
    chunk arrays out of the standalone circuit-limit Pine file.
    """
    if cache_path.exists():
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
        bands: Dict[str, List[str]] = {label: [] for label in BAND_ORDER}
        for symbol, label in (payload.get("symbols") or {}).items():
            if label in bands:
                bands[label].append(str(symbol).upper())
        for members in bands.values():
            members.sort()
        return bands, str(payload.get("updated_ist") or "")

    if pine_path.exists():
        text = pine_path.read_text(encoding="utf-8")
        bands = {label: [] for label in BAND_ORDER}
        for var_name, label in STANDALONE_BAND_VARS.items():
            match = re.search(
                rf"{var_name}\s*=.*?array\.from\((.*?)\)\s*(?:\n|$)",
                text,
                flags=re.DOTALL,
            )
            if not match:
                continue
            for literal in re.findall(r'"((?:\\.|[^"\\])*)"', match.group(1)):
                for token in literal.split(","):
                    token = token.strip()
                    if token and gen_circuits.SYMBOL_RE.match(token):
                        bands[label].append(token)
            bands[label] = sorted(set(bands[label]))
        updated_match = re.search(r'UPDATED_IST\s*=\s*"([^"]*)"', text)
        return bands, updated_match.group(1) if updated_match else ""

    raise FileNotFoundError(
        f"no circuits cache at {cache_path} and no standalone Pine at {pine_path}"
    )


def mf_records(ledger: dict, months: Sequence[str]) -> List[str]:
    """MF records in the standalone format: ``SYM,c1,c2,...`` ('-' = gap)."""
    records: List[str] = []
    for symbol in sorted(ledger.get("symbols") or {}):
        series = ledger["symbols"][symbol]
        cells = [
            str(series[month]) if isinstance(series.get(month), int) else "-"
            for month in months
        ]
        records.append(symbol + "," + ",".join(cells))
    return records


def _tenths(value: object) -> int:
    return int(round(float(value) * 10)) if isinstance(value, (int, float)) else -1


def ownership_rows(cache: dict) -> Tuple[List[Tuple[str, int, int, int]], str]:
    """Ownership rows ``(symbol, promoter, fii, dii)`` in tenths of a percent.

    Mirrors the standalone generator's cache semantics: ``p``/``f``/``d`` are
    percentages (``-1`` tenths when not reported); the quarter is the modal
    filing quarter across the cache.
    """
    rows: List[Tuple[str, int, int, int]] = []
    quarters: Counter = Counter()
    for symbol in sorted(cache):
        entry = cache.get(symbol)
        if not isinstance(entry, dict):
            continue
        if not gen_circuits.SYMBOL_RE.match(str(symbol).upper()):
            continue
        promoter = _tenths(entry.get("p"))
        fii = _tenths(entry.get("f"))
        dii = _tenths(entry.get("d"))
        # Universe placeholders (no filing yet) have all-null fields: skip them
        # so the Pine bundle only embeds symbols with real shareholding data.
        if promoter < 0 and fii < 0 and dii < 0:
            continue
        rows.append((symbol, promoter, fii, dii))
        if entry.get("q"):
            quarters[str(entry["q"])] += 1
    quarter = quarters.most_common(1)[0][0] if quarters else ""
    return rows, quarter


# --------------------------------------------------------------------------- #
# Unified single-record encoding (CE10117 token budget)
# --------------------------------------------------------------------------- #
# Every ticker name is stored at most once across the whole script:
#   SYM|B|MF|OWN   (trailing empty fields trimmed; 20% band B omitted)
# Band codes: ""=20%  "2"=2%  "5"=5%  "1"=10%  "N"=No Band  "X"=not in sec_list
# MF: one base-62 pair per month (".." = missing).  OWN: base-62 pairs of
# promoter/FII/DII in tenths of a percent (".." = not reported).  Records
# are ';'-delimited and every chunk starts and ends with ';'.

B62_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
BAND_CODES = {"2%": "2", "5%": "5", "10%": "1", "20%": "", "No Band": "N"}
CODE_BANDS = {code: label for label, code in BAND_CODES.items()}
CODE_BANDS["X"] = ""  # present in MF/Ownership but absent from sec_list.csv


def encode_b62_pair(value: int | None) -> str:
    """Lossless 2-char base-62 encoding; ``None`` (missing) -> ``".."``."""
    if value is None:
        return ".."
    if not 0 <= value <= 3842:
        raise ValueError(f"value {value} does not fit a base-62 pair (0..3842)")
    return B62_ALPHABET[value // 62] + B62_ALPHABET[value % 62]


def decode_b62_pair(pair: str) -> int:
    """Inverse of :func:`encode_b62_pair`; ``".."`` -> ``-1``."""
    if pair == "..":
        return -1
    return B62_ALPHABET.index(pair[0]) * 62 + B62_ALPHABET.index(pair[1])


def encode_mf_field(series: dict, months: Sequence[str]) -> str:
    pairs = []
    for month in months:
        value = series.get(month)
        pairs.append(encode_b62_pair(value if isinstance(value, int) else None))
    return "".join(pairs)


def encode_own_field(entry: dict) -> str:
    pairs = []
    for key in ("p", "f", "d"):
        tenths = _tenths(entry.get(key))
        pairs.append(encode_b62_pair(tenths if tenths >= 0 else None))
    return "".join(pairs)


def _has_real_ownership(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    return any(_tenths(entry.get(key)) >= 0 for key in ("p", "f", "d"))


def build_unified_records(
    bands: Dict[str, List[str]], mf_ledger: dict, months: Sequence[str], own_cache: dict
) -> List[str]:
    """Sorted union universe as ``SYM|B|MF|OWN`` records (trailing-trimmed)."""
    band_of: Dict[str, str] = {}
    for label in BAND_ORDER:
        for symbol in bands.get(label, []):
            band_of[symbol.upper()] = BAND_CODES[label]
    mf_symbols = mf_ledger.get("symbols") or {}
    own_symbols = {
        str(symbol).upper()
        for symbol, entry in own_cache.items()
        if _has_real_ownership(entry)
    }
    own_by_symbol = {str(symbol).upper(): entry for symbol, entry in own_cache.items()}
    universe = sorted(set(band_of) | set(mf_symbols) | own_symbols)
    records: List[str] = []
    for symbol in universe:
        if ";" in symbol or "|" in symbol:
            raise ValueError(f"symbol {symbol!r} contains a reserved delimiter")
        fields = [band_of.get(symbol, "X")]
        if symbol in mf_symbols:
            fields.append(encode_mf_field(mf_symbols[symbol], months))
        else:
            fields.append("")
        entry = own_by_symbol.get(symbol)
        fields.append(encode_own_field(entry) if symbol in own_symbols and isinstance(entry, dict) else "")
        while fields and fields[-1] == "":
            fields.pop()
        records.append(symbol if not fields else symbol + "|" + "|".join(fields))
    return records


def build_unified_chunks(records: Sequence[str], limit: int = MAX_CHUNK_CHARS) -> List[str]:
    """Pack records into ';'-wrapped chunks of at most ``limit`` chars."""
    chunks: List[str] = []
    current = ";"
    for record in records:
        token = record + ";"
        if len(current) > 1 and len(current) + len(token) > limit:
            chunks.append(current)
            current = ";" + token
        else:
            current += token
    chunks.append(current)
    assert all(len(chunk) <= limit for chunk in chunks), "chunk exceeds the cap"
    return chunks


def _unified_funcs(chunks: Sequence[str]) -> str:
    """``f_uni_partN`` functions (<=6 chunks each) + ``f_lookupUnified``."""
    out: List[str] = []
    groups = [list(chunks[i : i + CHUNKS_PER_FUNCTION]) for i in range(0, len(chunks), CHUNKS_PER_FUNCTION)] or [[]]
    for index, group in enumerate(groups, start=1):
        lines = [f"f_uni_part{index}(sym) =>", '    string found = ""']
        for chunk in group:
            lines += [
                '    if found == ""',
                f'        found := f_findUnifiedInChunk(sym, "{chunk}")',
            ]
        lines.append("    found")
        out.append("\n".join(lines))
    lines = ["f_lookupUnified(sym) =>", "    string found = f_uni_part1(sym)"]
    for index in range(2, len(groups) + 1):
        lines += [
            '    if found == ""',
            f"        found := f_uni_part{index}(sym)",
        ]
    lines.append("    found")
    out.append("\n".join(lines))
    return "\n\n".join(out)


# --------------------------------------------------------------------------- #
# Pine template — everything heavy lives in functions (CE10295 guard)
# --------------------------------------------------------------------------- #

PINE_TEMPLATE = r"""//@version=6
// ==========================================================================
// NSE ALL-IN-ONE (CIRCUITS + MF SCHEME COUNT + FUND OWNERSHIP) - AUTO GENERATED
// --------------------------------------------------------------------------
// Built offline by scripts/gen_combined.py from the three local caches:
// circuits (NSE sec_list), MF ledger (rolling monthly scheme counts) and the
// quarterly shareholding (SHP) cache. Zero scraping happens here.
//
// REBUILD   : python scripts/gen_combined.py
// ==========================================================================
indicator("NSE All-in-One (Circuits + MF Count + Ownership)", shorttitle="NSE AIO", overlay=true, max_lines_count=0, max_labels_count=0, max_boxes_count=0)

// ----------------------------- Inputs -------------------------------------
grpMain = "Modules & Layout"
showCircuits = input.bool(true, "Show Circuit Limit", group=grpMain)
showMf = input.bool(true, "Show MF Scheme Count", group=grpMain)
showOwnership = input.bool(true, "Show Fund Ownership", group=grpMain)
displayMode = input.string("Separate Tables", "Display mode", options=["Separate Tables", "Unified Panel"], tooltip="Separate Tables places each enabled module in its own corner (auto-stacking cleanly if two modules share a corner). Unified Panel combines all enabled modules into a single stacked panel with Vertical MF layout.", group=grpMain)
unifiedPos = input.string("Top Right", "Unified panel position", options=["Top Left", "Top Center", "Top Right", "Middle Left", "Middle Center", "Middle Right", "Bottom Left", "Bottom Center", "Bottom Right"], active=(displayMode == "Unified Panel"), group=grpMain)
sizeIn = input.string("Small", "Text size", options=["Tiny", "Small", "Normal", "Large"], group=grpMain)
bgIn = input.color(color.new(#131722, 12), "Panel background", group=grpMain)
headerBgIn = input.color(color.new(#2962FF, 20), "Header background", group=grpMain)
textIn = input.color(#E8EAED, "Text colour", group=grpMain)
mutedIn = input.color(#787B86, "Muted text colour", group=grpMain)
borderIn = input.color(color.new(#2A2E39, 40), "Border colour", group=grpMain)
symIn = input.string("", "Symbol override", tooltip="Leave blank to use the chart symbol", group=grpMain)

grpCir = "Circuit Limit"
cirPos = input.string("Top Right", "Position", options=["Top Left", "Top Center", "Top Right", "Middle Left", "Middle Center", "Middle Right", "Bottom Left", "Bottom Center", "Bottom Right"], active=(showCircuits and displayMode == "Separate Tables"), group=grpCir)
cirShowHeader = input.bool(false, "Show header banner", active=showCircuits, group=grpCir)
cirShowBreakdown = input.bool(false, "Show band breakdown counts", active=showCircuits, group=grpCir)
colB2 = input.color(#F23645, "Bands (2 / 5 / 10 / 20 / NB)", inline="cirBands", tooltip="2% circuit band", active=showCircuits, group=grpCir)
colB5 = input.color(#FF9800, "", inline="cirBands", tooltip="5% circuit band", active=showCircuits, group=grpCir)
colB10 = input.color(#FDD835, "", inline="cirBands", tooltip="10% circuit band", active=showCircuits, group=grpCir)
colB20 = input.color(#26A69A, "", inline="cirBands", tooltip="20% circuit band", active=showCircuits, group=grpCir)
colBNB = input.color(#787B86, "", inline="cirBands", tooltip="No band", active=showCircuits, group=grpCir)

grpMf = "MF Scheme Count"
mfPos = input.string("Bottom Right", "Position", options=["Top Left", "Top Center", "Top Right", "Middle Left", "Middle Center", "Middle Right", "Bottom Left", "Bottom Center", "Bottom Right"], active=(showMf and displayMode == "Separate Tables"), group=grpMf)
mfMonthsToShow = input.int(4, "Months to show", options=[4, 6, 8, 10], tooltip="Displays up to the selected number of available months (up to 10 as rolling history accumulates). Shows an em dash only for a per-stock gap.", active=showMf, group=grpMf)
mfLayoutMode = input.string("Horizontal", "Table layout (Separate mode)", options=["Horizontal", "Vertical"], tooltip="Applies when MF Scheme Count renders as its own standalone table. Unified Panel (and stacked corners) always use Vertical layout for clean proportions.", active=(showMf and displayMode == "Separate Tables"), group=grpMf)
mfColorTrend = input.bool(true, "Color trend (rising/falling)", active=showMf, group=grpMf)
mfShowHeader = input.bool(false, "Show header banner", active=showMf, group=grpMf)
mfShowZero = input.bool(true, "Show 0 for unheld NSE stocks", tooltip="A valid NSE stock that no scheme holds records a real 0. Membership is taken from the embedded circuit universe.", active=showMf, group=grpMf)
trendUpIn = input.color(#26A69A, "Rising count", active=(showMf and mfColorTrend), group=grpMf)
trendDownIn = input.color(#EF5350, "Falling count", active=(showMf and mfColorTrend), group=grpMf)

grpOwn = "Fund Ownership"
ownPos = input.string("Bottom Left", "Position", options=["Top Left", "Top Center", "Top Right", "Middle Left", "Middle Center", "Middle Right", "Bottom Left", "Bottom Center", "Bottom Right"], active=(showOwnership and displayMode == "Separate Tables"), group=grpOwn)
ownGoodIn = input.color(#26A69A, "Positive tint", active=showOwnership, group=grpOwn)
ownWarnIn = input.color(#FF9800, "Neutral tint", active=showOwnership, group=grpOwn)

// --------------------------- Constants ------------------------------------
UPDATED_IST = "__UPDATED_IST__"
N2 = __N2__
N5 = __N5__
N10 = __N10__
N20 = __N20__
NNB = __NNB__
OWN_QTR = "__OWN_QTR__"
OWN_UPDATED = "__GENERATED__"
N_MONTHS = __N_MONTHS__
B62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
MONTH_LABELS = __MONTH_LABELS__

// --------------------------- Tables ---------------------------------------
var table tbl1 = na
var table tbl2 = na
var table tbl3 = na

// ==========================================================================
//          All data chunks and rendering live in functions below (CE10295)
// ==========================================================================

// --------------------------- Small helpers --------------------------------
f_posOf(name) =>
    switch name
        "Top Left" => position.top_left
        "Top Center" => position.top_center
        "Top Right" => position.top_right
        "Middle Left" => position.middle_left
        "Middle Center" => position.middle_center
        "Middle Right" => position.middle_right
        "Bottom Left" => position.bottom_left
        "Bottom Center" => position.bottom_center
        => position.bottom_right

f_tblSize() =>
    switch sizeIn
        "Tiny" => size.tiny
        "Normal" => size.normal
        "Large" => size.large
        => size.small

f_findUnifiedInChunk(sym, chunk) =>
    string found = ""
    int p1 = str.pos(chunk, ";" + sym + "|")
    if p1 >= 0
        int start = p1 + str.length(sym) + 2
        string tail = str.substring(chunk, start)
        int p2 = str.pos(tail, ";")
        string payload = p2 >= 0 ? str.substring(tail, 0, p2) : tail
        found := "F|" + payload
    else
        if str.pos(chunk, ";" + sym + ";") >= 0
            found := "F|"
    found

f_b62(pair) =>
    pair == ".." ? -1 : str.pos(B62, str.substring(pair, 0, 1)) * 62 + str.pos(B62, str.substring(pair, 1, 2))

f_part(parts, idx) =>
    array.size(parts) > idx ? array.get(parts, idx) : ""

f_bandColor(b) =>
    switch b
        "2%" => colB2
        "5%" => colB5
        "10%" => colB10
        "20%" => colB20
        "No Band" => colBNB
        => textIn

f_monthTxt(idx) =>
    array.size(MONTH_LABELS) > idx ? array.get(MONTH_LABELS, idx) : "-"

f_mfCell(payload, idx) =>
    string cell = "—"
    if str.length(payload) >= idx * 2 + 2
        int value = f_b62(str.substring(payload, idx * 2, idx * 2 + 2))
        cell := value < 0 ? "—" : str.tostring(value)
    cell

f_mfNum(payload, idx) =>
    float result = na
    if str.length(payload) >= idx * 2 + 2
        int value = f_b62(str.substring(payload, idx * 2, idx * 2 + 2))
        result := value < 0 ? na : float(value)
    result

f_mfValueTxt(payload, held, zero, idx) =>
    held ? f_mfCell(payload, idx) : zero ? "0" : "n/a"

f_mfValueCol(payload, held, idx) =>
    color result = textIn
    if held and mfColorTrend
        float cur = f_mfNum(payload, idx)
        float prev = idx > 0 ? f_mfNum(payload, idx - 1) : na
        if not na(cur) and not na(prev)
            result := cur > prev ? trendUpIn : cur < prev ? trendDownIn : textIn
    result

f_ownField(payload, idx) =>
    float result = na
    if str.length(payload) >= idx * 2 + 2
        int tenths = f_b62(str.substring(payload, idx * 2, idx * 2 + 2))
        result := tenths >= 0 ? tenths / 10.0 : na
    result

f_pctTxt(value) =>
    na(value) ? "n/a" : str.tostring(value, "#.0") + "%"

f_cell(tbl, col, row, txt, tc, bg, ha) =>
    table.cell(tbl, col, row, txt, text_color=tc, text_size=f_tblSize(), bgcolor=bg, text_halign=ha)

f_cellB(tbl, col, row, txt) =>
    table.cell(tbl, col, row, txt, text_color=color.white, text_size=f_tblSize(), bgcolor=headerBgIn, text_halign=text.align_left, text_formatting=text.format_bold)

// --------------------------- Embedded data (in functions) -----------------
__UNI_FUNCS__

// --------------------------- Renderers (functions) ------------------------
f_divider(tbl, row, cols, label) =>
    sz = f_tblSize()
    table.cell(tbl, 0, row, label, text_color=textIn, text_size=sz, bgcolor=headerBgIn, text_halign=text.align_center, text_formatting=text.format_bold)
    if cols > 1
        table.merge_cells(tbl, 0, row, cols - 1, row)
    row + 1

f_renderCircuits(tbl, row, hdr, brd, bandTxt, selSym) =>
    int r = row
    if hdr
        f_cellB(tbl, 0, r, "NSE CIRCUIT LIMIT")
        table.merge_cells(tbl, 0, r, 1, r)
        r += 1
    f_cell(tbl, 0, r, "Symbol", textIn, bgIn, text.align_left)
    f_cell(tbl, 1, r, selSym, color.white, bgIn, text.align_right)
    r += 1
    f_cell(tbl, 0, r, "Circuit band", textIn, bgIn, text.align_left)
    f_cell(tbl, 1, r, bandTxt, color.white, color.new(f_bandColor(bandTxt), 20), text.align_right)
    r += 1
    f_cell(tbl, 0, r, "Updated (IST)", mutedIn, bgIn, text.align_left)
    f_cell(tbl, 1, r, UPDATED_IST, textIn, bgIn, text.align_right)
    r += 1
    if brd
        f_cell(tbl, 0, r, "2% band", colB2, bgIn, text.align_left)
        f_cell(tbl, 1, r, str.tostring(N2) + " syms", textIn, bgIn, text.align_right)
        r += 1
        f_cell(tbl, 0, r, "5% band", colB5, bgIn, text.align_left)
        f_cell(tbl, 1, r, str.tostring(N5) + " syms", textIn, bgIn, text.align_right)
        r += 1
        f_cell(tbl, 0, r, "10% band", colB10, bgIn, text.align_left)
        f_cell(tbl, 1, r, str.tostring(N10) + " syms", textIn, bgIn, text.align_right)
        r += 1
        f_cell(tbl, 0, r, "20% band", colB20, bgIn, text.align_left)
        f_cell(tbl, 1, r, str.tostring(N20) + " syms", textIn, bgIn, text.align_right)
        r += 1
        f_cell(tbl, 0, r, "No band", colBNB, bgIn, text.align_left)
        f_cell(tbl, 1, r, str.tostring(NNB) + " syms", textIn, bgIn, text.align_right)
        r += 1
    r

f_renderMfVert(tbl, row, hdr, startIdx, shown, selSym, payload, held, zero) =>
    int r = row
    if hdr
        f_cellB(tbl, 0, r, "MF SCHEME COUNT")
        table.merge_cells(tbl, 0, r, 1, r)
        r += 1
    f_cell(tbl, 0, r, "Symbol", textIn, bgIn, text.align_left)
    f_cell(tbl, 1, r, selSym, color.white, bgIn, text.align_right)
    r += 1
    for k = 0 to shown - 1
        int idx = startIdx + shown - 1 - k
        f_cell(tbl, 0, r, f_monthTxt(idx), mutedIn, bgIn, text.align_left)
        f_cell(tbl, 1, r, f_mfValueTxt(payload, held, zero, idx), f_mfValueCol(payload, held, idx), bgIn, text.align_right)
        r += 1
    r

f_renderMfHoriz(tbl, row, hdr, startIdx, shown, selSym, payload, held, zero) =>
    int r = row
    if hdr
        f_cellB(tbl, 0, r, "MF SCHEME COUNT")
        if shown > 0
            table.merge_cells(tbl, 0, r, shown, r)
        r += 1
    f_cell(tbl, 0, r, "Symbol", textIn, bgIn, text.align_left)
    for k = 0 to shown - 1
        int idx = startIdx + k
        f_cell(tbl, 1 + k, r, f_monthTxt(idx), mutedIn, bgIn, text.align_center)
    r += 1
    f_cell(tbl, 0, r, selSym, color.white, bgIn, text.align_left)
    for k = 0 to shown - 1
        int idx = startIdx + k
        f_cell(tbl, 1 + k, r, f_mfValueTxt(payload, held, zero, idx), f_mfValueCol(payload, held, idx), bgIn, text.align_right)
    r + 1

f_renderOwnership(tbl, row, hdr, selSym, payload) =>
    int r = row
    float ownPromoter = f_ownField(payload, 0)
    float ownFii = f_ownField(payload, 1)
    float ownDii = f_ownField(payload, 2)
    float ownPublic = na(ownPromoter) ? na : 100.0 - ownPromoter
    float ownOther = (na(ownPublic) or na(ownFii) or na(ownDii)) ? na : ownPublic - ownFii - ownDii
    color promoterCol = na(ownPromoter) ? textIn : ownPromoter >= 50 ? ownGoodIn : ownWarnIn
    if hdr
        f_cellB(tbl, 0, r, "NSE FUND OWNERSHIP")
        table.merge_cells(tbl, 0, r, 1, r)
        r += 1
    f_cell(tbl, 0, r, "Symbol", textIn, bgIn, text.align_left)
    f_cell(tbl, 1, r, selSym, color.white, bgIn, text.align_right)
    r += 1
    f_cell(tbl, 0, r, "Quarter", textIn, bgIn, text.align_left)
    f_cell(tbl, 1, r, OWN_QTR, textIn, bgIn, text.align_right)
    r += 1
    f_cell(tbl, 0, r, "Promoter", textIn, bgIn, text.align_left)
    f_cell(tbl, 1, r, f_pctTxt(ownPromoter), promoterCol, bgIn, text.align_right)
    r += 1
    f_cell(tbl, 0, r, "FII / FPI", textIn, bgIn, text.align_left)
    f_cell(tbl, 1, r, f_pctTxt(ownFii), textIn, bgIn, text.align_right)
    r += 1
    f_cell(tbl, 0, r, "DII / MF", textIn, bgIn, text.align_left)
    f_cell(tbl, 1, r, f_pctTxt(ownDii), textIn, bgIn, text.align_right)
    r += 1
    f_cell(tbl, 0, r, "Public", textIn, bgIn, text.align_left)
    f_cell(tbl, 1, r, f_pctTxt(ownPublic), textIn, bgIn, text.align_right)
    r += 1
    f_cell(tbl, 0, r, "Other public", textIn, bgIn, text.align_left)
    f_cell(tbl, 1, r, f_pctTxt(ownOther), textIn, bgIn, text.align_right)
    r += 1
    f_cell(tbl, 0, r, "Updated (IST)", mutedIn, bgIn, text.align_left)
    f_cell(tbl, 1, r, OWN_UPDATED, textIn, bgIn, text.align_right)
    r + 1

f_renderAnchorGroup(posStr, cols, rows, incCir, incMf, incOwn, stacked, mfVert, selSym, cirBandTxt, mfPayload, mfHeld, mfZero, mfStart, mfShown, ownPayload) =>
    table tbl = table.new(f_posOf(posStr), math.max(cols, 1), math.max(rows, 1), bgcolor=bgIn, border_color=borderIn, border_width=1)
    int r = 0
    if incCir
        if stacked
            r := f_divider(tbl, r, cols, "CIRCUIT LIMIT")
        r := f_renderCircuits(tbl, r, stacked ? false : cirShowHeader, cirShowBreakdown, cirBandTxt, selSym)
    if incMf
        if stacked
            r := f_divider(tbl, r, cols, "MF SCHEMES")
        if mfVert
            r := f_renderMfVert(tbl, r, stacked ? false : mfShowHeader, mfStart, mfShown, selSym, mfPayload, mfHeld, mfZero)
        else
            r := f_renderMfHoriz(tbl, r, stacked ? false : mfShowHeader, mfStart, mfShown, selSym, mfPayload, mfHeld, mfZero)
    if incOwn
        if stacked
            r := f_divider(tbl, r, cols, "FUND OWNERSHIP")
        r := f_renderOwnership(tbl, r, not stacked, selSym, ownPayload)
    tbl

f_runLastBar(overrideSym) =>
    string chartSym = str.upper(str.replace(str.replace(syminfo.ticker, ".NS", ""), "NSE:", ""))
    string trimmed = str.upper(str.trim(overrideSym))
    string selSym = trimmed != "" ? trimmed : chartSym
    string uni = ""
    if showCircuits or showMf or showOwnership
        uni := f_lookupUnified(selSym)
    string[] uniParts = str.split(uni, "|")
    string bandCode = f_part(uniParts, 1)
    string cirBandTxt = uni == "" or bandCode == "X" ? "n/a" : bandCode == "2" ? "2%" : bandCode == "5" ? "5%" : bandCode == "1" ? "10%" : bandCode == "N" ? "No Band" : "20%"
    string mfPayload = f_part(uniParts, 2)
    string ownPayload = f_part(uniParts, 3)
    bool mfHeld = mfPayload != ""
    bool mfZero = mfShowZero and uni != "" and bandCode != "X" and not mfHeld
    int shown = math.min(math.max(mfMonthsToShow, 0), N_MONTHS)
    int startIdx = N_MONTHS - shown
    bool unified = displayMode == "Unified Panel"
    string aCir = unified ? unifiedPos : cirPos
    string aMf = unified ? unifiedPos : mfPos
    string aOwn = unified ? unifiedPos : ownPos
    string slot1Anchor = showCircuits ? aCir : showMf ? aMf : showOwnership ? aOwn : ""
    bool in1Cir = showCircuits and aCir == slot1Anchor
    bool in1Mf = showMf and aMf == slot1Anchor
    bool in1Own = showOwnership and aOwn == slot1Anchor
    string slot2Anchor = (showMf and not in1Mf) ? aMf : (showOwnership and not in1Own) ? aOwn : ""
    bool in2Cir = showCircuits and aCir == slot2Anchor and not in1Cir
    bool in2Mf = showMf and aMf == slot2Anchor and not in1Mf
    bool in2Own = showOwnership and aOwn == slot2Anchor and not in1Own
    string slot3Anchor = (showOwnership and not in1Own and not in2Own) ? aOwn : ""
    bool in3Own = showOwnership and aOwn == slot3Anchor and not in1Own and not in2Own
    table t1 = na
    table t2 = na
    table t3 = na
    if slot1Anchor != ""
        bool stacked1 = unified or ((in1Cir ? 1 : 0) + (in1Mf ? 1 : 0) + (in1Own ? 1 : 0) > 1)
        bool mfVert1 = stacked1 or mfLayoutMode == "Vertical"
        int cols1 = in1Mf and not mfVert1 ? shown + 1 : 2
        int cirRows1 = in1Cir ? (stacked1 ? 1 : 0) + (stacked1 ? 0 : (cirShowHeader ? 1 : 0)) + 3 + (cirShowBreakdown ? 5 : 0) : 0
        int mfRows1 = in1Mf ? (stacked1 ? 1 : 0) + (stacked1 ? 0 : (mfShowHeader ? 1 : 0)) + (mfVert1 ? 1 + shown : 2) : 0
        int ownRows1 = in1Own ? 9 : 0
        t1 := f_renderAnchorGroup(slot1Anchor, cols1, cirRows1 + mfRows1 + ownRows1, in1Cir, in1Mf, in1Own, stacked1, mfVert1, selSym, cirBandTxt, mfPayload, mfHeld, mfZero, startIdx, shown, ownPayload)
    if slot2Anchor != ""
        bool stacked2 = unified or ((in2Cir ? 1 : 0) + (in2Mf ? 1 : 0) + (in2Own ? 1 : 0) > 1)
        bool mfVert2 = stacked2 or mfLayoutMode == "Vertical"
        int cols2 = in2Mf and not mfVert2 ? shown + 1 : 2
        int cirRows2 = in2Cir ? (stacked2 ? 1 : 0) + (stacked2 ? 0 : (cirShowHeader ? 1 : 0)) + 3 + (cirShowBreakdown ? 5 : 0) : 0
        int mfRows2 = in2Mf ? (stacked2 ? 1 : 0) + (stacked2 ? 0 : (mfShowHeader ? 1 : 0)) + (mfVert2 ? 1 + shown : 2) : 0
        int ownRows2 = in2Own ? 9 : 0
        t2 := f_renderAnchorGroup(slot2Anchor, cols2, cirRows2 + mfRows2 + ownRows2, in2Cir, in2Mf, in2Own, stacked2, mfVert2, selSym, cirBandTxt, mfPayload, mfHeld, mfZero, startIdx, shown, ownPayload)
    if slot3Anchor != ""
        bool stacked3 = unified or (in3Own ? 1 : 0) > 1
        bool mfVert3 = stacked3 or mfLayoutMode == "Vertical"
        t3 := f_renderAnchorGroup(slot3Anchor, 2, 9, false, false, in3Own, stacked3, mfVert3, selSym, cirBandTxt, mfPayload, mfHeld, mfZero, startIdx, shown, ownPayload)
    [t1, t2, t3]

// --------------------------- Main (tiny) ----------------------------------
if barstate.islast
    if not na(tbl1)
        table.delete(tbl1)
        tbl1 := na
    if not na(tbl2)
        table.delete(tbl2)
        tbl2 := na
    if not na(tbl3)
        table.delete(tbl3)
        tbl3 := na
    [newTbl1, newTbl2, newTbl3] = f_runLastBar(symIn)
    tbl1 := newTbl1
    tbl2 := newTbl2
    tbl3 := newTbl3
"""


def render_pine(
    bands: Dict[str, List[str]],
    circuits_updated: str,
    mf_ledger: dict,
    own_cache: dict,
    generated_ist: datetime,
    limit: int = MAX_CHUNK_CHARS,
) -> Tuple[str, Dict[str, int]]:
    months = gen_mf_count.ledger_months(mf_ledger)[-gen_mf_count.MAX_MONTHS_EMBEDDED:]
    _own_rows, own_quarter = ownership_rows(own_cache)
    unified_records = build_unified_records(bands, mf_ledger, months, own_cache)
    unified_chunks = build_unified_chunks(unified_records, limit)

    month_labels = (
        "array.from({})".format(
            ", ".join(f'"{gen_mf_count.month_label(m)}"' for m in months)
        )
        if months
        else "array.new<string>()"
    )
    counts = {label: len(bands.get(label, [])) for label in BAND_ORDER}

    pine = (
        PINE_TEMPLATE.replace("__UPDATED_IST__", circuits_updated or "n/a")
        .replace("__N2__", str(counts["2%"]))
        .replace("__N5__", str(counts["5%"]))
        .replace("__N10__", str(counts["10%"]))
        .replace("__N20__", str(counts["20%"]))
        .replace("__NNB__", str(counts["No Band"]))
        .replace("__OWN_QTR__", own_quarter or "n/a")
        .replace("__GENERATED__", gen_mf_count.stamp(generated_ist))
        .replace("__N_MONTHS__", str(len(months)))
        .replace("__MONTH_LABELS__", month_labels)
        .replace("__UNI_FUNCS__", _unified_funcs(unified_chunks))
    )
    stats = {
        "circuits": sum(counts.values()),
        "mf_held": len(mf_ledger.get("symbols") or {}),
        "ownership": len(_own_rows),
        "months": len(months),
        "circuit_chunks": len(unified_chunks),
        "mf_chunks": len(unified_chunks),
        "own_chunks": len(unified_chunks),
        "unified_records": len(unified_records),
        "unified_chunks": len(unified_chunks),
    }
    return pine, stats


def rebuild_after_refresh(
    circuits_cache: Path | None = None,
    mf_history: Path | None = None,
    shp_cache: Path | None = None,
    out: Path | None = None,
) -> bool:
    """Best-effort All-in-One rebuild after a standalone generator refresh.

    Called by gen_circuits/gen_mf_count/gen_ownership mains (only when they
    wrote to their default output path) so refreshing any single source can
    never leave the bundle stale against the on-disk caches -- the skew that
    broke the parity tests and the scheduled circuits workflow.  Failures
    are reported but never fail the standalone generator itself."""
    args: List[str] = []
    if circuits_cache is not None:
        args += ["--circuits-cache", str(circuits_cache)]
    if mf_history is not None:
        args += ["--mf-history", str(mf_history)]
    if shp_cache is not None:
        args += ["--shp-cache", str(shp_cache)]
    if out is not None:
        args += ["--out", str(out)]
    print("[combined] refreshing All-in-One bundle from local caches ...")
    try:
        return main(args) == 0
    except Exception as exc:  # noqa: BLE001 - bundle is a convenience here
        print(f"[combined] WARNING: auto-rebuild failed: {exc}", file=sys.stderr)
        return False


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build output/nse_all_in_one.pine from local caches (zero network)"
    )
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--circuits-cache", default=str(DEFAULT_CIRCUITS_CACHE))
    parser.add_argument("--circuits-pine", default=str(DEFAULT_CIRCUITS_PINE))
    parser.add_argument("--mf-history", default=str(DEFAULT_MF_HISTORY))
    parser.add_argument("--shp-cache", default=str(DEFAULT_SHP_CACHE))
    parser.add_argument("--chunk-size", type=int, default=MAX_CHUNK_CHARS)
    args = parser.parse_args(argv)

    try:
        bands, circuits_updated = load_circuits(
            Path(args.circuits_cache), Path(args.circuits_pine)
        )
        mf_ledger = gen_mf_count.load_history(Path(args.mf_history))
        own_cache = json.loads(Path(args.shp_cache).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"[combined] ERROR: cannot load local caches: {exc}", file=sys.stderr)
        return 2

    # Non-destructive cache validation: never overwrite a good bundle with one
    # built from a missing/empty source cache.  The existing output is kept.
    problems: List[str] = []
    if not any(bands.get(label) for label in BAND_ORDER):
        problems.append("circuits cache/pine has no symbols")
    if not isinstance(mf_ledger, dict) or not mf_ledger.get("symbols"):
        problems.append("mf_history cache has no symbols")
    elif not gen_mf_count.ledger_months(mf_ledger):
        problems.append("mf_history cache has no usable months")
    if not isinstance(own_cache, dict) or not own_cache:
        problems.append("shp_cache is empty or not an object")
    if problems:
        print(
            "[combined] ERROR: invalid local caches (" + "; ".join(problems) + "); "
            "keeping existing output untouched",
            file=sys.stderr,
        )
        return 2

    pine, stats = render_pine(
        bands,
        circuits_updated,
        mf_ledger,
        own_cache,
        datetime.now(gen_mf_count.IST),
        limit=args.chunk_size,
    )

    longest = max(
        (len(m.group(1)) for m in re.finditer(r'"((?:\\.|[^"\\])*)"', pine)),
        default=0,
    )
    if len(pine) >= MAX_PINE_CHARS or longest > args.chunk_size:
        print(
            f"[combined] ERROR: size guard tripped (chars={len(pine)}, "
            f"longest literal={longest}); keeping existing output untouched",
            file=sys.stderr,
        )
        return 1

    out_path = Path(args.out)
    gen_circuits.write_atomic(out_path, pine)
    print(f"[combined] wrote {out_path} ({len(pine):,} chars)")
    print(
        f"[combined]   unified records={stats['unified_records']} in "
        f"{stats['unified_chunks']} chunks (circuits={stats['circuits']}, "
        f"mf held={stats['mf_held']} x {stats['months']} months, "
        f"ownership={stats['ownership']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
