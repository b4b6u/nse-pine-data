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
        rows.append(
            (symbol, _tenths(entry.get("p")), _tenths(entry.get("f")), _tenths(entry.get("d")))
        )
        if entry.get("q"):
            quarters[str(entry["q"])] += 1
    quarter = quarters.most_common(1)[0][0] if quarters else ""
    return rows, quarter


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

f_findInList(sym, chunk) =>
    str.contains("," + chunk + ",", "," + sym + ",")

f_findRecord(sym, chunk) =>
    string payload = ""
    string[] tokens = str.split(chunk, ";")
    for j = 0 to array.size(tokens) - 1
        string token = array.get(tokens, j)
        if str.startswith(token, sym + ",")
            payload := str.substring(token, str.length(sym) + 1, str.length(token))
    payload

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
    string cell = "-"
    if str.length(payload) > 0
        string[] parts = str.split(payload, ",")
        if array.size(parts) > idx
            cell := array.get(parts, idx)
    cell == "-" ? "—" : cell

f_mfNum(payload, idx) =>
    float result = na
    string cell = f_mfCell(payload, idx)
    if cell != "—"
        result := str.tonumber(cell)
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
    if str.length(payload) > 0
        string[] parts = str.split(payload, ",")
        if array.size(parts) > idx
            float raw = str.tonumber(array.get(parts, idx))
            if not na(raw) and raw >= 0
                result := raw / 10.0
    result

f_pctTxt(value) =>
    na(value) ? "n/a" : str.tostring(value, "#.0") + "%"

// --------------------------- Embedded data (in functions) -----------------
__CIRCUITS_FUNCS__

__MF_FUNCS__

__OWN_FUNCS__

// --------------------------- Renderers (functions) ------------------------
f_divider(tbl, row, cols, label) =>
    sz = f_tblSize()
    table.cell(tbl, 0, row, label, text_color=textIn, text_size=sz, bgcolor=headerBgIn, text_halign=text.align_center, text_formatting=text.format_bold)
    if cols > 1
        table.merge_cells(tbl, 0, row, cols - 1, row)
    row + 1

f_renderCircuits(tbl, row, hdr, brd, bandTxt, selSym) =>
    sz = f_tblSize()
    int r = row
    if hdr
        table.cell(tbl, 0, r, "NSE CIRCUIT LIMIT", text_color=color.white, text_size=sz, bgcolor=headerBgIn, text_halign=text.align_left, text_formatting=text.format_bold)
        table.merge_cells(tbl, 0, r, 1, r)
        r += 1
    table.cell(tbl, 0, r, "Symbol", text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, r, selSym, text_color=color.white, text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
    r += 1
    table.cell(tbl, 0, r, "Circuit band", text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, r, bandTxt, text_color=color.white, text_size=sz, bgcolor=color.new(f_bandColor(bandTxt), 20), text_halign=text.align_right)
    r += 1
    table.cell(tbl, 0, r, "Updated (IST)", text_color=mutedIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, r, UPDATED_IST, text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
    r += 1
    if brd
        table.cell(tbl, 0, r, "2% band", text_color=colB2, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(tbl, 1, r, str.tostring(N2) + " syms", text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
        r += 1
        table.cell(tbl, 0, r, "5% band", text_color=colB5, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(tbl, 1, r, str.tostring(N5) + " syms", text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
        r += 1
        table.cell(tbl, 0, r, "10% band", text_color=colB10, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(tbl, 1, r, str.tostring(N10) + " syms", text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
        r += 1
        table.cell(tbl, 0, r, "20% band", text_color=colB20, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(tbl, 1, r, str.tostring(N20) + " syms", text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
        r += 1
        table.cell(tbl, 0, r, "No band", text_color=colBNB, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(tbl, 1, r, str.tostring(NNB) + " syms", text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
        r += 1
    r

f_renderMfVert(tbl, row, hdr, startIdx, shown, selSym, payload, held, zero) =>
    sz = f_tblSize()
    int r = row
    if hdr
        table.cell(tbl, 0, r, "MF SCHEME COUNT", text_color=color.white, text_size=sz, bgcolor=headerBgIn, text_halign=text.align_left, text_formatting=text.format_bold)
        table.merge_cells(tbl, 0, r, 1, r)
        r += 1
    table.cell(tbl, 0, r, "Symbol", text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, r, selSym, text_color=color.white, text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
    r += 1
    for k = 0 to shown - 1
        int idx = startIdx + shown - 1 - k
        table.cell(tbl, 0, r, f_monthTxt(idx), text_color=mutedIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(tbl, 1, r, f_mfValueTxt(payload, held, zero, idx), text_color=f_mfValueCol(payload, held, idx), text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
        r += 1
    r

f_renderMfHoriz(tbl, row, hdr, startIdx, shown, selSym, payload, held, zero) =>
    sz = f_tblSize()
    int r = row
    if hdr
        table.cell(tbl, 0, r, "MF SCHEME COUNT", text_color=color.white, text_size=sz, bgcolor=headerBgIn, text_halign=text.align_left, text_formatting=text.format_bold)
        if shown > 0
            table.merge_cells(tbl, 0, r, shown, r)
        r += 1
    table.cell(tbl, 0, r, "Symbol", text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
    for k = 0 to shown - 1
        int idx = startIdx + k
        table.cell(tbl, 1 + k, r, f_monthTxt(idx), text_color=mutedIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_center)
    r += 1
    table.cell(tbl, 0, r, selSym, text_color=color.white, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
    for k = 0 to shown - 1
        int idx = startIdx + k
        table.cell(tbl, 1 + k, r, f_mfValueTxt(payload, held, zero, idx), text_color=f_mfValueCol(payload, held, idx), text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
    r + 1

f_renderOwnership(tbl, row, hdr, selSym, payload) =>
    sz = f_tblSize()
    int r = row
    float ownPromoter = f_ownField(payload, 0)
    float ownFii = f_ownField(payload, 1)
    float ownDii = f_ownField(payload, 2)
    float ownPublic = na(ownPromoter) ? na : 100.0 - ownPromoter
    float ownOther = (na(ownPublic) or na(ownFii) or na(ownDii)) ? na : ownPublic - ownFii - ownDii
    color promoterCol = na(ownPromoter) ? textIn : ownPromoter >= 50 ? ownGoodIn : ownWarnIn
    if hdr
        table.cell(tbl, 0, r, "NSE FUND OWNERSHIP", text_color=color.white, text_size=sz, bgcolor=headerBgIn, text_halign=text.align_left, text_formatting=text.format_bold)
        table.merge_cells(tbl, 0, r, 1, r)
        r += 1
    table.cell(tbl, 0, r, "Symbol", text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, r, selSym, text_color=color.white, text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
    r += 1
    table.cell(tbl, 0, r, "Quarter", text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, r, OWN_QTR, text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
    r += 1
    table.cell(tbl, 0, r, "Promoter", text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, r, f_pctTxt(ownPromoter), text_color=promoterCol, text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
    r += 1
    table.cell(tbl, 0, r, "FII / FPI", text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, r, f_pctTxt(ownFii), text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
    r += 1
    table.cell(tbl, 0, r, "DII / MF", text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, r, f_pctTxt(ownDii), text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
    r += 1
    table.cell(tbl, 0, r, "Public", text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, r, f_pctTxt(ownPublic), text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
    r += 1
    table.cell(tbl, 0, r, "Other public", text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, r, f_pctTxt(ownOther), text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
    r += 1
    table.cell(tbl, 0, r, "Updated (IST)", text_color=mutedIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, r, OWN_UPDATED, text_color=textIn, text_size=sz, bgcolor=bgIn, text_halign=text.align_right)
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
    string cirBandTxt = "n/a"
    string mfPayload = ""
    string ownPayload = ""
    bool mfHeld = false
    bool mfZero = false
    if showCircuits
        cirBandTxt := f_lookupCircuit(selSym)
    if showMf
        mfPayload := f_lookupMf(selSym)
        mfHeld := str.length(mfPayload) > 0
        mfZero := mfShowZero and f_lookupCircuit(selSym) != ""
    if showOwnership
        ownPayload := f_lookupOwn(selSym)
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


def _chunks_of(items: Sequence, per: int = CHUNKS_PER_FUNCTION) -> List[List]:
    groups = [list(items[i : i + per]) for i in range(0, len(items), per)]
    return groups or [[]]


def _circuit_funcs(bands: Dict[str, List[str]], limit: int) -> str:
    """``f_cir_partN`` functions (<=6 chunks each) + ``f_lookupCircuit``."""
    flat: List[Tuple[str, str]] = []
    for label in BAND_ORDER:
        for chunk in gen_circuits.build_chunks(sorted(bands.get(label, [])), limit):
            flat.append((label, chunk))
    out: List[str] = []
    for index, group in enumerate(_chunks_of(flat), start=1):
        lines = [f"f_cir_part{index}(sym) =>", '    string found = ""']
        for label, chunk in group:
            lines += [
                '    if found == ""',
                f'        if f_findInList(sym, "{chunk}")',
                f'            found := "{label}"',
            ]
        lines.append("    found")
        out.append("\n".join(lines))
    parts = len(_chunks_of(flat))
    lines = ["f_lookupCircuit(sym) =>", f"    string band = f_cir_part1(sym)"]
    for index in range(2, parts + 1):
        lines += [
            '    if band == ""',
            f"        band := f_cir_part{index}(sym)",
        ]
    lines.append("    band")
    out.append("\n".join(lines))
    return "\n\n".join(out)


def _record_funcs(prefix: str, lookup: str, chunks: Sequence[str]) -> str:
    """``f_<prefix>_partN`` functions (<=6 chunks each) + orchestrator."""
    out: List[str] = []
    for index, group in enumerate(_chunks_of(list(chunks)), start=1):
        lines = [f"f_{prefix}_part{index}(sym) =>", '    string payload = ""']
        for chunk in group:
            lines += [
                '    if payload == ""',
                f'        payload := f_findRecord(sym, "{chunk}")',
            ]
        lines.append("    payload")
        out.append("\n".join(lines))
    parts = len(_chunks_of(list(chunks)))
    lines = [f"{lookup}(sym) =>", f"    string payload = f_{prefix}_part1(sym)"]
    for index in range(2, parts + 1):
        lines += [
            '    if payload == ""',
            f"        payload := f_{prefix}_part{index}(sym)",
        ]
    lines.append("    payload")
    out.append("\n".join(lines))
    return "\n\n".join(out)


def render_pine(
    bands: Dict[str, List[str]],
    circuits_updated: str,
    mf_ledger: dict,
    own_cache: dict,
    generated_ist: datetime,
    limit: int = MAX_CHUNK_CHARS,
) -> Tuple[str, Dict[str, int]]:
    months = gen_mf_count.ledger_months(mf_ledger)[-gen_mf_count.MAX_MONTHS_EMBEDDED:]
    mf_chunks = gen_mf_count.build_chunks(mf_records(mf_ledger, months), limit)
    own_rows, own_quarter = ownership_rows(own_cache)
    own_chunks = gen_ownership.build_payload_chunks(own_rows, limit)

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
        .replace("__CIRCUITS_FUNCS__", _circuit_funcs(bands, limit))
        .replace("__MF_FUNCS__", _record_funcs("mf", "f_lookupMf", mf_chunks))
        .replace("__OWN_FUNCS__", _record_funcs("own", "f_lookupOwn", own_chunks))
    )
    stats = {
        "circuits": sum(counts.values()),
        "mf_held": len(mf_ledger.get("symbols") or {}),
        "ownership": len(own_rows),
        "months": len(months),
        "circuit_chunks": sum(
            len(gen_circuits.build_chunks(sorted(bands.get(l, [])), limit))
            for l in BAND_ORDER
        ),
        "mf_chunks": len(mf_chunks),
        "own_chunks": len(own_chunks),
    }
    return pine, stats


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
        f"[combined]   circuits={stats['circuits']} ({stats['circuit_chunks']} chunks), "
        f"mf held={stats['mf_held']} x {stats['months']} months ({stats['mf_chunks']} chunks), "
        f"ownership={stats['ownership']} ({stats['own_chunks']} chunks)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
