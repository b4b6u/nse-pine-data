"""Unit tests for scripts/gen_combined.py (the offline All-in-One bundle).

Everything here is synthetic and offline: small band maps, a tiny MF ledger
and a tiny SHP cache are rendered in-memory; no real data file is touched.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import gen_circuits  # noqa: E402
import gen_combined  # noqa: E402
import gen_mf_count  # noqa: E402
import validate_outputs  # noqa: E402

BANDS = {
    "2%": ["RELIANCE"],
    "5%": ["TCS"],
    "10%": ["INFY"],
    "20%": ["HDFCBANK", "SAKSOFT", "SKYWAYS", "AAAUNHELD"],
    "No Band": ["XYZNB"],
}

MF_LEDGER = {
    "symbols": {
        "RELIANCE": {"2026-07": 658, "2026-08": 653, "2026-09": 672, "2026-10": 665},
        "TCS": {"2026-07": 460, "2026-08": 456, "2026-09": 448, "2026-10": 466},
        "INFY": {"2026-07": 612, "2026-08": 602, "2026-09": 594, "2026-10": 587},
        "HDFCBANK": {"2026-07": 729, "2026-08": 730, "2026-09": 751, "2026-10": 748},
        "SAKSOFT": {"2026-07": 0, "2026-08": 0, "2026-09": 1, "2026-10": 1},
        "SKYWAYS": {"2026-07": 0, "2026-08": 17, "2026-09": 7, "2026-10": 7},
    }
}

OWN_CACHE = {
    "RELIANCE": {"p": 50.0, "f": 10.5, "d": 5.2, "q": "30-Sep-2026"},
    "TCS": {"p": 71.7, "f": None, "d": 8.1, "q": "30-Sep-2026"},
    "INFY": {"p": 0.0, "f": 15.0, "d": 20.0, "q": "30-Sep-2026"},
}


def _render() -> str:
    pine, _stats = gen_combined.render_pine(
        BANDS,
        "12-Dec-2026 13:09 IST",
        MF_LEDGER,
        OWN_CACHE,
        datetime.now(gen_mf_count.IST),
    )
    return pine


def test_combined_header_and_size_guards():
    pine = _render()
    assert pine.startswith("//@version=6")
    assert "overlay=true" in pine.splitlines()[10]
    assert len(pine) < 150_000
    assert validate_outputs.longest_literal(pine) <= 2_500
    assert validate_outputs.count_const_declarations(pine) == 0
    assert validate_outputs.find_input_option_clashes(pine) == []
    assert validate_outputs.find_bad_continuations(pine) == []


def test_combined_defaults_and_input_names():
    pine = _render()
    assert 'displayMode = input.string("Separate Tables"' in pine
    assert 'cirPos = input.string("Top Right"' in pine
    assert 'mfPos = input.string("Bottom Right"' in pine
    assert 'ownPos = input.string("Bottom Left"' in pine
    assert 'unifiedPos = input.string("Top Right"' in pine
    for name in ("showCircuits", "showMf", "showOwnership", "mfMonthsToShow", "mfLayoutMode"):
        assert re.search(rf"{name} = input\.", pine), name
    # Rolling history can grow to 10 embedded months in the bundle too.
    assert "options=[4, 6, 8, 10]" in pine


def test_combined_forces_mf_vertical_when_stacked_or_unified():
    pine = _render()
    assert re.search(r'mfVert1 = stacked1 or mfLayoutMode == "Vertical"', pine)
    assert "bool unified = displayMode == \"Unified Panel\"" in pine
    # Rendering lives in functions; the global main body stays tiny (CE10295).
    assert "f_renderMfVert(" in pine and "f_renderAnchorGroup(" in pine
    assert pine.count("if barstate.islast") == 1
    assert validate_outputs.count_main_body_statements(pine) <= 80
    assert validate_outputs.find_global_large_literals(pine) == []
    assert validate_outputs.find_overloaded_functions(pine) == []
    assert validate_outputs.find_inline_title_violations(pine) == []


def test_combined_embeds_mf_milestones_and_unheld_logic():
    pine = _render()
    records = _decode_unified(pine)
    assert records["RELIANCE"]["mf"] == [658, 653, 672, 665]
    assert records["TCS"]["mf"] == [460, 456, 448, 466]
    assert records["INFY"]["mf"] == [612, 602, 594, 587]
    assert records["HDFCBANK"]["mf"] == [729, 730, 751, 748]
    assert records["SAKSOFT"]["mf"] == [0, 0, 1, 1]
    assert records["SKYWAYS"]["mf"] == [0, 17, 7, 7]
    assert "Jul-26" in pine and "Oct-26" in pine
    # Unheld-but-valid NSE: AAAUNHELD is in the unified table (20% band,
    # empty code) with NO MF field, so Pine renders a real "0"; a non-NSE
    # ticker is absent entirely and renders "n/a". No SEC list is embedded.
    assert records["AAAUNHELD"]["band_code"] == ""
    assert records["AAAUNHELD"]["mf"] is None
    assert "AAPL" not in records
    assert "SEC_CHUNKS" not in pine and "SEC0" not in pine
    assert 'bandCode != "X" and not mfHeld' in pine
    assert 'held ? f_mfCell(payload, idx) : zero ? "0" : "n/a"' in pine


def test_combined_embeds_ownership_tenths_and_quarter():
    pine = _render()
    records = _decode_unified(pine)
    assert records["RELIANCE"]["own"] == [500, 105, 52]  # tenths, lossless
    assert records["TCS"]["own"] == [717, -1, 81]
    assert 'OWN_QTR = "30-Sep-2026"' in pine


def test_combined_circuits_universe_and_counts():
    pine = _render()
    records = _decode_unified(pine)
    for token in ("RELIANCE", "TCS", "INFY", "HDFCBANK", "XYZNB"):
        assert token in records
    assert records["RELIANCE"]["band_code"] == "2"
    assert records["XYZNB"]["band_code"] == "N"
    assert "N2 = 1" in pine and "N20 = 4" in pine and "NNB = 1" in pine


def test_load_circuits_prefers_cache(tmp_path):
    cache = tmp_path / "circuits_cache.json"
    cache.write_text(
        json.dumps(
            {
                "updated_ist": "01-Jan-2026 09:15 IST",
                "counts": {"2%": 1},
                "symbols": {"RELIANCE": "2%", "TCS": "5%"},
            }
        ),
        encoding="utf-8",
    )
    bands, updated = gen_combined.load_circuits(cache, tmp_path / "missing.pine")
    assert bands["2%"] == ["RELIANCE"]
    assert bands["5%"] == ["TCS"]
    assert updated == "01-Jan-2026 09:15 IST"


def test_load_circuits_falls_back_to_standalone_pine(tmp_path):
    small = {band: ["AAA", "BBB"] for band in gen_circuits.BANDS}
    pine_path = tmp_path / "nse_circuit_limit.pine"
    pine_path.write_text(
        gen_circuits.render_pine(
            bands=small,
            chunks={b: gen_circuits.build_chunks(small[b]) for b in small},
            generated_ist=datetime.now(gen_mf_count.IST),
            source="test",
        ),
        encoding="utf-8",
    )
    bands, _updated = gen_combined.load_circuits(tmp_path / "absent.json", pine_path)
    assert bands["2%"] == ["AAA", "BBB"]
    assert bands["No Band"] == ["AAA", "BBB"]


def test_load_circuits_missing_everything_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        gen_combined.load_circuits(tmp_path / "a.json", tmp_path / "b.pine")


def test_circuits_cache_write_and_resolve_paths(tmp_path):
    out = tmp_path / "output" / "nse_circuit_limit.pine"
    resolved = gen_circuits.resolve_cache_path(None, out)
    assert resolved == tmp_path / "data" / "circuits_cache.json"

    elsewhere = tmp_path / "elsewhere" / "x.pine"
    assert gen_circuits.resolve_cache_path(None, elsewhere) == (
        tmp_path / "elsewhere" / "circuits_cache.json"
    )
    assert gen_circuits.resolve_cache_path("custom.json", elsewhere) == Path("custom.json")

    cache = tmp_path / "circuits_cache.json"
    gen_circuits.write_circuits_cache(
        cache, BANDS_TO_BAND_KEYS, datetime.now(gen_mf_count.IST)
    )
    payload = json.loads(cache.read_text(encoding="utf-8"))
    assert payload["symbols"]["RELIANCE"] == "2%"
    assert payload["counts"] == {"2%": 1, "5%": 1, "10%": 1, "20%": 4, "No Band": 1}


# gen_circuits band keys are "2"/"5"/...; the cache stores display labels.
BANDS_TO_BAND_KEYS = {
    "2": ["RELIANCE"],
    "5": ["TCS"],
    "10": ["INFY"],
    "20": ["HDFCBANK", "SAKSOFT", "SKYWAYS", "AAAUNHELD"],
    "No Band": ["XYZNB"],
}


def test_combined_validator_counts_and_floors(tmp_path):
    path = tmp_path / "nse_all_in_one.pine"
    path.write_text(_render(), encoding="utf-8")
    row = validate_outputs.validate_file(path, "combined")
    assert row["symbols"] == 8  # circuit universe
    assert row["mf_symbols"] == 6
    assert row["own_symbols"] == 3
    # Tiny synthetic data trips only the coverage floors, never the
    # Separate-default / forced-vertical structural checks.
    assert all("floor" in error for error in row["errors"])


def test_combined_main_end_to_end_offline(tmp_path):
    circuits_cache = tmp_path / "circuits_cache.json"
    circuits_cache.write_text(
        json.dumps(
            {
                "updated_ist": "12-Dec-2026 13:09 IST",
                "symbols": {
                    symbol: label
                    for label, members in BANDS.items()
                    for symbol in members
                },
            }
        ),
        encoding="utf-8",
    )
    mf_history = tmp_path / "mf_history.json"
    mf_history.write_text(json.dumps(MF_LEDGER), encoding="utf-8")
    shp_cache = tmp_path / "shp_cache.json"
    shp_cache.write_text(json.dumps(OWN_CACHE), encoding="utf-8")
    out = tmp_path / "nse_all_in_one.pine"

    rc = gen_combined.main(
        [
            "--circuits-cache",
            str(circuits_cache),
            "--circuits-pine",
            str(tmp_path / "missing.pine"),
            "--mf-history",
            str(mf_history),
            "--shp-cache",
            str(shp_cache),
            "--out",
            str(out),
        ]
    )
    assert rc == 0
    text = out.read_text(encoding="utf-8")
    assert text.startswith("//@version=6")
    assert _decode_unified(text)["RELIANCE"]["mf"] == [658, 653, 672, 665]


def _decode_unified(pine: str) -> dict:
    """Decode symbol -> {band_code, mf, own} from f_uni_part* literals.

    ``mf`` is a list of ints (``-1`` = missing month) or ``None`` when the
    record carries no MF field; ``own`` is tenths ``[p, f, d]`` or ``None``."""
    records = {}
    for literal in validate_outputs.function_literals(pine, "f_uni_part"):
        for record in literal.split(";"):
            if not record:
                continue
            fields = record.split("|")
            symbol = fields[0]
            mf_field = fields[2] if len(fields) > 2 else ""
            own_field = fields[3] if len(fields) > 3 else ""
            records[symbol] = {
                "band_code": fields[1] if len(fields) > 1 else "",
                "mf": (
                    [gen_combined.decode_b62_pair(mf_field[i : i + 2]) for i in range(0, len(mf_field), 2)]
                    if mf_field
                    else None
                ),
                "own": (
                    [gen_combined.decode_b62_pair(own_field[i : i + 2]) for i in range(0, 6, 2)]
                    if own_field
                    else None
                ),
            }
    return records


def _decode_mf_records(pine: str) -> dict:
    return {
        symbol: [str(v) for v in rec["mf"]]
        for symbol, rec in _decode_unified(pine).items()
        if rec["mf"] is not None
    }


def test_combined_milestones_decode_from_function_chunks():
    records = _decode_mf_records(_render())
    assert records["RELIANCE"] == ["658", "653", "672", "665"]
    assert records["TCS"] == ["460", "456", "448", "466"]
    assert records["INFY"] == ["612", "602", "594", "587"]
    assert records["HDFCBANK"] == ["729", "730", "751", "748"]
    assert records["SAKSOFT"] == ["0", "0", "1", "1"]
    assert records["SKYWAYS"] == ["0", "17", "7", "7"]
    assert "AAAUNHELD" not in records  # valid NSE (circuits) but unheld -> Pine "0"


def test_combined_data_functions_hold_few_chunks_each():
    pine = _render()
    counts = {}
    for kind, name, _lineno, line in validate_outputs._iter_scopes(pine):
        if kind == "function" and name and "_part" in name:
            counts[name] = counts.get(name, 0) + sum(
                1
                for literal in validate_outputs._LITERAL_RE.findall(line)
                if len(literal) > 200
            )
    assert counts  # synthetic render still emits part functions
    assert max(counts.values()) <= 6


def test_combined_inline_titles_follow_cw10026_rule():
    pine = _render()
    assert 'colB2 = input.color(#F23645, "Bands (2 / 5 / 10 / 20 / NB)"' in pine
    assert 'tooltip="5% circuit band"' in pine
    assert 'colB5 = input.color(#FF9800, ""' in pine
    assert validate_outputs.find_inline_title_violations(pine) == []


def test_b62_round_trip_values():
    for value in (0, 1, 17, 61, 62, 658, 751, 3842):
        pair = gen_combined.encode_b62_pair(value)
        assert len(pair) == 2
        assert gen_combined.decode_b62_pair(pair) == value
    assert gen_combined.encode_b62_pair(None) == ".."
    assert gen_combined.decode_b62_pair("..") == -1
    with pytest.raises(ValueError):
        gen_combined.encode_b62_pair(3843)


def _load_real_caches():
    circuits_path = PROJECT_ROOT / "data" / "circuits_cache.json"
    mf_path = PROJECT_ROOT / "data" / "mf_history.json"
    shp_path = PROJECT_ROOT / "data" / "shp_cache.json"
    if not (circuits_path.exists() and mf_path.exists() and shp_path.exists()):
        pytest.skip("real caches not present")
    bands, _updated = gen_combined.load_circuits(
        circuits_path, PROJECT_ROOT / "output" / "nse_circuit_limit.pine"
    )
    mf_ledger = gen_mf_count.load_history(mf_path)
    own_cache = json.loads(shp_path.read_text(encoding="utf-8"))
    return bands, mf_ledger, own_cache


def test_unified_round_trip_full_parity_with_real_caches():
    bands, mf_ledger, own_cache = _load_real_caches()
    pine = (PROJECT_ROOT / "output" / "nse_all_in_one.pine").read_text(encoding="utf-8")
    records = _decode_unified(pine)
    months = gen_mf_count.ledger_months(mf_ledger)[-gen_mf_count.MAX_MONTHS_EMBEDDED:]

    # Universe: sorted union of all three sources, each ticker exactly once.
    expected_symbols = set()
    for label in gen_combined.BAND_ORDER:
        expected_symbols.update(bands.get(label, []))
    expected_symbols.update(mf_ledger.get("symbols") or {})
    expected_symbols.update(own_cache)
    assert set(records) == expected_symbols

    label_by_code = {"": "20%", "2": "2%", "5": "5%", "1": "10%", "N": "No Band"}
    mismatches = []
    for symbol in expected_symbols:
        decoded = records[symbol]
        # Circuits band (X = absent from sec_list).
        expected_label = next(
            (label for label in gen_combined.BAND_ORDER if symbol in bands.get(label, [])),
            None,
        )
        if expected_label is None:
            if decoded["band_code"] != "X":
                mismatches.append(f"{symbol}: band_code {decoded['band_code']} != X")
        elif label_by_code.get(decoded["band_code"]) != expected_label:
            mismatches.append(f"{symbol}: band {decoded['band_code']} != {expected_label}")
        # MF monthly counts (-1 = missing month).
        series = (mf_ledger.get("symbols") or {}).get(symbol)
        if series is None:
            if decoded["mf"] is not None:
                mismatches.append(f"{symbol}: unexpected MF field")
        else:
            expected_mf = [
                series[m] if isinstance(series.get(m), int) else -1 for m in months
            ]
            if decoded["mf"] != expected_mf:
                mismatches.append(f"{symbol}: MF {decoded['mf']} != {expected_mf}")
        # Ownership tenths (-1 = not reported).  Universe placeholders (no
        # filing yet: p/f/d all null) carry no OWN field.
        entry = own_cache.get(symbol)
        if not isinstance(entry, dict) or not gen_combined._has_real_ownership(entry):
            if decoded["own"] is not None:
                mismatches.append(f"{symbol}: unexpected OWN field")
        else:
            expected_own = [gen_combined._tenths(entry.get(k)) for k in ("p", "f", "d")]
            if decoded["own"] != expected_own:
                mismatches.append(f"{symbol}: OWN {decoded['own']} != {expected_own}")
    assert mismatches == []
    assert "AAPL" not in records


def test_ten_month_mf_history_stays_under_literal_budget():
    bands, mf_ledger, own_cache = _load_real_caches()
    # Extend the real ledger synthetically to a full 10 months.
    extended = {"symbols": {}}
    extra_months = ["2026-01", "2026-02", "2026-03", "2026-04", "2026-05", "2026-06"]
    for symbol, series in (mf_ledger.get("symbols") or {}).items():
        merged = {month: series.get(month, 0) for month in extra_months}
        merged.update(series)
        extended["symbols"][symbol] = merged
    pine, _stats = gen_combined.render_pine(
        bands, "12-Dec-2026 13:09 IST", extended, own_cache, datetime.now(gen_mf_count.IST)
    )
    total = validate_outputs.total_literal_chars(pine)
    assert total <= validate_outputs.COMBINED_MAX_LITERAL_CHARS
    assert len(_decode_unified(pine)["RELIANCE"]["mf"]) == 10


# --- Pine-semantics simulation: 2-arg str.pos + [begin, end) str.substring ---


def _pine_substr(source: str, begin: int, end: int | None = None) -> str:
    """Exact Pine v6 str.substring semantics: [begin, end), or to-end."""
    return source[begin:] if end is None else source[begin:end]


def _sim_find_unified_in_chunk(symbol: str, chunk: str) -> str:
    """Mirror of f_findUnifiedInChunk in the generated Pine."""
    p1 = chunk.find(";" + symbol + "|")
    if p1 >= 0:
        start = p1 + len(symbol) + 2
        tail = _pine_substr(chunk, start)
        p2 = tail.find(";")
        payload = _pine_substr(tail, 0, p2) if p2 >= 0 else tail
        return "F|" + payload
    if chunk.find(";" + symbol + ";") >= 0:
        return "F|"
    return ""


def _sim_lookup_unified(symbol: str, chunks) -> str:
    for chunk in chunks:
        found = _sim_find_unified_in_chunk(symbol, chunk)
        if found != "":
            return found
    return ""


def _sim_b62_pair(field: str, idx: int) -> int:
    """Mirror of f_b62(str.substring(field, idx*2, idx*2+2))."""
    pair = _pine_substr(field, idx * 2, idx * 2 + 2)
    if pair == "..":
        return -1
    return gen_combined.B62_ALPHABET.index(pair[0]) * 62 + gen_combined.B62_ALPHABET.index(pair[1])


def _sim_decode_symbol(symbol: str, chunks):
    uni = _sim_lookup_unified(symbol, chunks)
    assert uni.startswith("F|"), symbol
    parts = uni.split("|")
    band_code = parts[1] if len(parts) > 1 else ""
    mf_field = parts[2] if len(parts) > 2 else ""
    own_field = parts[3] if len(parts) > 3 else ""
    return {
        "band_code": band_code,
        "mf": [_sim_b62_pair(mf_field, i) for i in range(len(mf_field) // 2)] if mf_field else None,
        "own": [_sim_b62_pair(own_field, i) for i in range(3)] if own_field else None,
    }


def test_pine_semantics_simulation_synthetic_milestones():
    pine = _render()
    chunks = validate_outputs.function_literals(pine, "f_uni_part")
    expected_mf = {
        "RELIANCE": [658, 653, 672, 665],
        "TCS": [460, 456, 448, 466],
        "INFY": [612, 602, 594, 587],
        "HDFCBANK": [729, 730, 751, 748],
        "SAKSOFT": [0, 0, 1, 1],
        "SKYWAYS": [0, 17, 7, 7],
    }
    for symbol, expected in expected_mf.items():
        decoded = _sim_decode_symbol(symbol, chunks)
        assert decoded["mf"] == expected, symbol
        # Months 2..4 (indices 1..3) exercise the (idx*2, idx*2+2) slicing.
        assert decoded["mf"][1:] == expected[1:], symbol
    # Ownership pairs: (0,2) promoter, (2,4) FII, (4,6) DII.
    assert _sim_decode_symbol("RELIANCE", chunks)["own"] == [500, 105, 52]
    assert _sim_decode_symbol("TCS", chunks)["own"] == [717, -1, 81]
    unheld = _sim_decode_symbol("AAAUNHELD", chunks)
    assert unheld["band_code"] == "" and unheld["mf"] is None
    assert _sim_lookup_unified("AAPL", chunks) == ""
    # The old length-style slicing (idx*2, 2) with end-index semantics
    # yields "" for idx >= 1 -- the latent bug this test guards against.
    mf_field = _sim_lookup_unified("RELIANCE", chunks).split("|")[2]
    assert _pine_substr(mf_field, 2, 2) == ""


def test_pine_semantics_simulation_matches_real_outputs():
    pine = (PROJECT_ROOT / "output" / "nse_all_in_one.pine").read_text(encoding="utf-8")
    chunks = validate_outputs.function_literals(pine, "f_uni_part")
    # Ledger months 2026-07 .. 2026-11 (latest upstream disclosure Nov-26).
    expected_mf = {
        "RELIANCE": [658, 656, 675, 665, 677],
        "TCS": [460, 460, 449, 466, 488],
        "INFY": [612, 601, 593, 586, 595],
        "HDFCBANK": [729, 727, 748, 745, 755],
        "SAKSOFT": [0, 0, 1, 1, 1],
        "SKYWAYS": [0, 17, 7, 7, 7],
    }
    reference = _decode_unified(pine)
    for symbol, expected in expected_mf.items():
        simulated = _sim_decode_symbol(symbol, chunks)
        assert simulated["mf"] == expected, symbol
        assert simulated["own"] == reference[symbol]["own"], symbol
    # Full-universe: Pine-semantics simulation == Python decoder everywhere.
    for symbol, expected in reference.items():
        simulated = _sim_decode_symbol(symbol, chunks)
        assert simulated["mf"] == expected["mf"], symbol
        assert simulated["own"] == expected["own"], symbol
        assert simulated["band_code"] == expected["band_code"], symbol
    assert _sim_lookup_unified("AAPL", chunks) == ""


def test_circuits_refresh_auto_rebuilds_combined(tmp_path, monkeypatch):
    """A default-output circuits refresh must never leave the bundle stale."""
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    synthetic_bands = {
        "2": ["RELIANCE"], "5": [], "10": [], "20": ["TCS"], "No Band": [],
    }
    monkeypatch.setattr(gen_circuits, "DEFAULT_OUT", out_dir / "nse_circuit_limit.pine")
    monkeypatch.setattr(gen_combined, "DEFAULT_OUT", out_dir / "nse_all_in_one.pine")
    monkeypatch.setattr(gen_circuits, "fetch_sec_list_csv", lambda **kw: "unused")
    monkeypatch.setattr(gen_circuits, "parse_sec_list", lambda text: synthetic_bands)

    rc = gen_circuits.main(["--min-symbols", "1"])
    assert rc == 0
    combined = out_dir / "nse_all_in_one.pine"
    assert combined.exists()
    assert (out_dir / "data" / "circuits_cache.json").exists() or (
        tmp_path / "data" / "circuits_cache.json"
    ).exists()

    # --no-combined suppresses the rebuild (hermetic/test runs).
    combined.unlink()
    rc = gen_circuits.main(["--min-symbols", "1", "--no-combined"])
    assert rc == 0
    assert not combined.exists()
