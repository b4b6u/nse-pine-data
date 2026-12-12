#!/usr/bin/env python3
"""Build the All-in-One Pine Script v6 indicator from local caches only.

Zero network scraping: circuits come from ``data/circuits_cache.json`` (or,
failing that, are parsed back out of ``output/nse_circuit_limit.pine``), MF
scheme counts from the rolling ledger ``data/mf_history.json``, and fund
ownership from the XBRL cache ``data/shp_cache.json``.

The bundled script embeds the Circuits band universe (~3,648 NSE symbols)
and derives MF "valid NSE equity" membership from it, so the standalone MF
script's separate unheld-ticker list (~20k chars) is not duplicated.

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

BAND_ORDER = ("2%", "5%", "10%", "20%", "No Band")
BAND_VARS = {
    "2%": "CIR_B2",
    "5%": "CIR_B5",
    "10%": "CIR_B10",
    "20%": "CIR_B20",
    "No Band": "CIR_BNB",
}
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


def _array_block(name: str, chunks: Sequence[str]) -> str:
    return gen_mf_count._array_block(name, chunks)


# --------------------------------------------------------------------------- #
# Pine template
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
colB2 = input.color(#F23645, "2% band", inline="cirBands", active=showCircuits, group=grpCir)
colB5 = input.color(#FF9800, "5% band", inline="cirBands", active=showCircuits, group=grpCir)
colB10 = input.color(#FDD835, "10% band", inline="cirBands", active=showCircuits, group=grpCir)
colB20 = input.color(#26A69A, "20% band", inline="cirBands", active=showCircuits, group=grpCir)
colBNB = input.color(#787B86, "No band", inline="cirBands", active=showCircuits, group=grpCir)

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

// --------------------- Helpers --------------------------------------------
pos_of(name) =>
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

tblSize = switch sizeIn
    "Tiny" => size.tiny
    "Normal" => size.normal
    "Large" => size.large
    => size.small

chartSym = str.upper(str.replace(str.replace(syminfo.ticker, ".NS", ""), "NSE:", ""))
overrideSym = str.upper(str.trim(symIn))
sym = overrideSym != "" ? overrideSym : chartSym

// --------------------------- Embedded data --------------------------------
__CIRCUITS_BLOCK__
__MF_BLOCK__
__OWNERSHIP_BLOCK__

// --------------------------- Lookups --------------------------------------
in_chunks(array<string> chunks, string needle) =>
    bool hit = false
    int n = array.size(chunks)
    if n > 0
        for i = 0 to n - 1
            if not hit and str.contains("," + array.get(chunks, i) + ",", "," + needle + ",")
                hit := true
    hit

band_of(string s) =>
    in_chunks(CIR_B2, s) ? "2%" : in_chunks(CIR_B5, s) ? "5%" : in_chunks(CIR_B10, s) ? "10%" : in_chunks(CIR_B20, s) ? "20%" : in_chunks(CIR_BNB, s) ? "No Band" : "n/a"

band_color(string b) =>
    switch b
        "2%" => colB2
        "5%" => colB5
        "10%" => colB10
        "20%" => colB20
        "No Band" => colBNB
        => textIn

in_circuits(string s) =>
    in_chunks(CIR_B2, s) or in_chunks(CIR_B5, s) or in_chunks(CIR_B10, s) or in_chunks(CIR_B20, s) or in_chunks(CIR_BNB, s)

read_rec(array<string> chunks, string s) =>
    string payload = ""
    int n = array.size(chunks)
    if n > 0
        for i = 0 to n - 1
            if str.length(payload) == 0
                string[] tokens = str.split(array.get(chunks, i), ";")
                for j = 0 to array.size(tokens) - 1
                    string token = array.get(tokens, j)
                    if str.startswith(token, s + ",")
                        payload := str.substring(token, str.length(s) + 1, str.length(token))
    payload

mf_cell(string payload, int idx) =>
    string cell = "-"
    if str.length(payload) > 0
        string[] parts = str.split(payload, ",")
        if array.size(parts) > idx
            cell := array.get(parts, idx)
    cell == "-" ? "—" : cell

mf_num(string payload, int idx) =>
    float result = na
    string cell = mf_cell(payload, idx)
    if cell != "—"
        result := str.tonumber(cell)
    result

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

month_txt(int idx) =>
    array.size(MONTH_LABELS) > idx ? array.get(MONTH_LABELS, idx) : "-"

// Lookup results, filled inside barstate.islast only for enabled modules.
var string cirBandTxt = "n/a"
var string mfPayload = ""
var bool mfHeld = false
var bool mfZero = false
var string ownPayload = ""

// --------------------------- Draw helpers ---------------------------------
divider(tbl, r, cols, label) =>
    table.cell(tbl, 0, r, label, text_color=textIn, text_size=tblSize, bgcolor=headerBgIn, text_halign=text.align_center, text_formatting=text.format_bold)
    if cols > 1
        table.merge_cells(tbl, 0, r, cols - 1, r)
    r + 1

draw_circuits(tbl, r, hdr, brd) =>
    int row = r
    if hdr
        table.cell(tbl, 0, row, "NSE CIRCUIT LIMIT", text_color=color.white, text_size=tblSize, bgcolor=headerBgIn, text_halign=text.align_left, text_formatting=text.format_bold)
        table.merge_cells(tbl, 0, row, 1, row)
        row += 1
    table.cell(tbl, 0, row, "Symbol", text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, row, sym, text_color=color.white, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
    row += 1
    table.cell(tbl, 0, row, "Circuit band", text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, row, cirBandTxt, text_color=color.white, text_size=tblSize, bgcolor=color.new(band_color(cirBandTxt), 20), text_halign=text.align_right)
    row += 1
    table.cell(tbl, 0, row, "Updated (IST)", text_color=mutedIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, row, UPDATED_IST, text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
    row += 1
    if brd
        table.cell(tbl, 0, row, "2% band", text_color=colB2, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(tbl, 1, row, str.tostring(N2) + " syms", text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
        row += 1
        table.cell(tbl, 0, row, "5% band", text_color=colB5, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(tbl, 1, row, str.tostring(N5) + " syms", text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
        row += 1
        table.cell(tbl, 0, row, "10% band", text_color=colB10, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(tbl, 1, row, str.tostring(N10) + " syms", text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
        row += 1
        table.cell(tbl, 0, row, "20% band", text_color=colB20, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(tbl, 1, row, str.tostring(N20) + " syms", text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
        row += 1
        table.cell(tbl, 0, row, "No band", text_color=colBNB, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(tbl, 1, row, str.tostring(NNB) + " syms", text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
        row += 1
    row

mf_value_txt(int idx) =>
    mfHeld ? mf_cell(mfPayload, idx) : mfZero ? "0" : "n/a"

mf_value_col(int idx) =>
    color result = textIn
    if mfHeld and mfColorTrend
        float cur = mf_num(mfPayload, idx)
        float prev = idx > 0 ? mf_num(mfPayload, idx - 1) : na
        if not na(cur) and not na(prev)
            result := cur > prev ? trendUpIn : cur < prev ? trendDownIn : textIn
    result

draw_mf_vertical(tbl, r, hdr, startIdx, shown) =>
    int row = r
    if hdr
        table.cell(tbl, 0, row, "MF SCHEME COUNT", text_color=color.white, text_size=tblSize, bgcolor=headerBgIn, text_halign=text.align_left, text_formatting=text.format_bold)
        table.merge_cells(tbl, 0, row, 1, row)
        row += 1
    table.cell(tbl, 0, row, "Symbol", text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, row, sym, text_color=color.white, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
    row += 1
    for k = 0 to shown - 1
        int idx = startIdx + shown - 1 - k
        table.cell(tbl, 0, row, month_txt(idx), text_color=mutedIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
        table.cell(tbl, 1, row, mf_value_txt(idx), text_color=mf_value_col(idx), text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
        row += 1
    row

draw_mf_horizontal(tbl, r, hdr, startIdx, shown) =>
    int row = r
    if hdr
        table.cell(tbl, 0, row, "MF SCHEME COUNT", text_color=color.white, text_size=tblSize, bgcolor=headerBgIn, text_halign=text.align_left, text_formatting=text.format_bold)
        if shown > 0
            table.merge_cells(tbl, 0, row, shown, row)
        row += 1
    table.cell(tbl, 0, row, "Symbol", text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    for k = 0 to shown - 1
        int idx = startIdx + k
        table.cell(tbl, 1 + k, row, month_txt(idx), text_color=mutedIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_center)
    row += 1
    table.cell(tbl, 0, row, sym, text_color=color.white, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    for k = 0 to shown - 1
        int idx = startIdx + k
        table.cell(tbl, 1 + k, row, mf_value_txt(idx), text_color=mf_value_col(idx), text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
    row + 1

draw_ownership(tbl, r, hdr) =>
    int row = r
    float ownPromoter = own_field(ownPayload, 0)
    float ownFii = own_field(ownPayload, 1)
    float ownDii = own_field(ownPayload, 2)
    float ownPublic = na(ownPromoter) ? na : 100.0 - ownPromoter
    float ownOther = (na(ownPublic) or na(ownFii) or na(ownDii)) ? na : ownPublic - ownFii - ownDii
    color promoterCol = na(ownPromoter) ? textIn : ownPromoter >= 50 ? ownGoodIn : ownWarnIn
    if hdr
        table.cell(tbl, 0, row, "NSE FUND OWNERSHIP", text_color=color.white, text_size=tblSize, bgcolor=headerBgIn, text_halign=text.align_left, text_formatting=text.format_bold)
        table.merge_cells(tbl, 0, row, 1, row)
        row += 1
    table.cell(tbl, 0, row, "Symbol", text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, row, sym, text_color=color.white, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
    row += 1
    table.cell(tbl, 0, row, "Quarter", text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, row, OWN_QTR, text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
    row += 1
    table.cell(tbl, 0, row, "Promoter", text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, row, pct_txt(ownPromoter), text_color=promoterCol, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
    row += 1
    table.cell(tbl, 0, row, "FII / FPI", text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, row, pct_txt(ownFii), text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
    row += 1
    table.cell(tbl, 0, row, "DII / MF", text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, row, pct_txt(ownDii), text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
    row += 1
    table.cell(tbl, 0, row, "Public", text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, row, pct_txt(ownPublic), text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
    row += 1
    table.cell(tbl, 0, row, "Other public", text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, row, pct_txt(ownOther), text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
    row += 1
    table.cell(tbl, 0, row, "Updated (IST)", text_color=mutedIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_left)
    table.cell(tbl, 1, row, OWN_UPDATED, text_color=textIn, text_size=tblSize, bgcolor=bgIn, text_halign=text.align_right)
    row + 1

// --------------------------- Tables ---------------------------------------
var table tbl1 = na
var table tbl2 = na
var table tbl3 = na

if barstate.islast
    if showCircuits
        cirBandTxt := band_of(sym)
    if showMf
        mfPayload := read_rec(MF_CHUNKS, sym)
        mfHeld := str.length(mfPayload) > 0
        mfZero := mfShowZero and in_circuits(sym)
    if showOwnership
        ownPayload := read_rec(OW_CHUNKS, sym)

    unified = displayMode == "Unified Panel"
    aCir = unified ? unifiedPos : cirPos
    aMf = unified ? unifiedPos : mfPos
    aOwn = unified ? unifiedPos : ownPos
    shown = math.min(math.max(mfMonthsToShow, 0), N_MONTHS)
    startIdx = N_MONTHS - shown

    slot1Anchor = showCircuits ? aCir : showMf ? aMf : showOwnership ? aOwn : ""
    in1Cir = showCircuits and aCir == slot1Anchor
    in1Mf = showMf and aMf == slot1Anchor
    in1Own = showOwnership and aOwn == slot1Anchor
    slot2Anchor = (showMf and not in1Mf) ? aMf : (showOwnership and not in1Own) ? aOwn : ""
    in2Cir = showCircuits and aCir == slot2Anchor and not in1Cir
    in2Mf = showMf and aMf == slot2Anchor and not in1Mf
    in2Own = showOwnership and aOwn == slot2Anchor and not in1Own
    slot3Anchor = (showOwnership and not in1Own and not in2Own) ? aOwn : ""
    in3Cir = false
    in3Mf = false
    in3Own = showOwnership and aOwn == slot3Anchor and not in1Own and not in2Own

    if not na(tbl1)
        table.delete(tbl1)
        tbl1 := na
    if not na(tbl2)
        table.delete(tbl2)
        tbl2 := na
    if not na(tbl3)
        table.delete(tbl3)
        tbl3 := na

__SLOTS__
"""


def _slot_code(slot: int) -> str:
    """Pine block rendering one anchor slot (1..3); modules in cir/mf/own order."""
    i = slot
    lines = [
        f'    if slot{i}Anchor != ""',
        f'        stacked{i} = unified or ((in{i}Cir ? 1 : 0) + (in{i}Mf ? 1 : 0) + (in{i}Own ? 1 : 0) > 1)',
        f'        mfVert{i} = stacked{i} or mfLayoutMode == "Vertical"',
        f'        cols{i} = in{i}Mf and not mfVert{i} ? shown + 1 : 2',
        f'        cirRows{i} = in{i}Cir ? (stacked{i} ? 1 : 0) + (stacked{i} ? 0 : (cirShowHeader ? 1 : 0)) + 3 + (cirShowBreakdown ? 5 : 0) : 0',
        f'        mfRows{i} = in{i}Mf ? (stacked{i} ? 1 : 0) + (stacked{i} ? 0 : (mfShowHeader ? 1 : 0)) + (mfVert{i} ? 1 + shown : 2) : 0',
        f'        ownRows{i} = in{i}Own ? 9 : 0',
        f'        totalRows{i} = cirRows{i} + mfRows{i} + ownRows{i}',
        f'        tbl{i} := table.new(pos_of(slot{i}Anchor), math.max(cols{i}, 1), math.max(totalRows{i}, 1), bgcolor=bgIn, border_color=borderIn, border_width=1)',
        f'        r{i} = 0',
        f'        if in{i}Cir',
        f'            if stacked{i}',
        f'                r{i} := divider(tbl{i}, r{i}, cols{i}, "CIRCUIT LIMIT")',
        f'            r{i} := draw_circuits(tbl{i}, r{i}, stacked{i} ? false : cirShowHeader, cirShowBreakdown)',
        f'        if in{i}Mf',
        f'            if stacked{i}',
        f'                r{i} := divider(tbl{i}, r{i}, cols{i}, "MF SCHEMES")',
        f'            if mfVert{i}',
        f'                r{i} := draw_mf_vertical(tbl{i}, r{i}, stacked{i} ? false : mfShowHeader, startIdx, shown)',
        f'            else',
        f'                r{i} := draw_mf_horizontal(tbl{i}, r{i}, stacked{i} ? false : mfShowHeader, startIdx, shown)',
        f'        if in{i}Own',
        f'            if stacked{i}',
        f'                r{i} := divider(tbl{i}, r{i}, cols{i}, "FUND OWNERSHIP")',
        f'            r{i} := draw_ownership(tbl{i}, r{i}, not stacked{i})',
    ]
    return "\n".join(lines)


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

    circuit_parts = []
    for label in BAND_ORDER:
        chunks = gen_circuits.build_chunks(sorted(bands.get(label, [])), limit)
        circuit_parts.append(_array_block(BAND_VARS[label], chunks))
    circuits_block = "\n".join(circuit_parts)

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
        .replace("__CIRCUITS_BLOCK__", circuits_block)
        .replace("__MF_BLOCK__", _array_block("MF_CHUNKS", mf_chunks))
        .replace("__OWNERSHIP_BLOCK__", _array_block("OW_CHUNKS", own_chunks))
        .replace("__SLOTS__", "\n\n".join(_slot_code(i) for i in (1, 2, 3)))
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
