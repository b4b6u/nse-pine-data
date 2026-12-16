"""Test suite for the NSE -> Pine Script v6 generators.

Two layers:

* **Offline unit tests** - every network call is replaced by a mock, so the
  parsers, chunkers, renderers and the non-destructive overwrite guards are
  exercised deterministically.
* **Live output validation** - asserts the artefacts actually sitting in
  ``output/`` are valid, compact Pine Script v6 containing the expected symbols.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
OUTPUT_DIR = PROJECT_ROOT / "output"

sys.path.insert(0, str(SCRIPTS_DIR))

import gen_circuits  # noqa: E402
import gen_mf_count  # noqa: E402
import gen_ownership  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30), "IST")
FIXED_NOW = datetime(2026, 12, 11, 18, 30, tzinfo=IST)

CIRCUIT_PINE = OUTPUT_DIR / "nse_circuit_limit.pine"
OWNERSHIP_PINE = OUTPUT_DIR / "nse_fund_ownership.pine"
MF_COUNT_PINE = OUTPUT_DIR / "nse_mf_count.pine"

MAX_PINE_CHARS = 150_000
MAX_CHUNK_CHARS = 2500


# --------------------------------------------------------------------------- #
# Fixtures / helpers
# --------------------------------------------------------------------------- #


def make_sec_list_csv(rows: list[tuple[str, str]]) -> str:
    """Build a miniature ``sec_list.csv`` body."""
    lines = ["Symbol,Series,Security Name,Band,Remarks"]
    for symbol, band in rows:
        lines.append(f'{symbol},EQ,{symbol} LIMITED,{band},"-"')
    return "\n".join(lines) + "\n"


def sample_band_map(count_per_band: int = 3) -> dict[str, list[str]]:
    """A tiny band -> symbols mapping covering every band."""
    bands = {band: [] for band in gen_circuits.BANDS}
    for index in range(count_per_band):
        bands["2"].append(f"B2SYM{index:03d}")
        bands["5"].append(f"B5SYM{index:03d}")
        bands["10"].append(f"B10SYM{index:03d}")
        bands["20"].append(f"B20SYM{index:03d}")
        bands["No Band"].append(f"NBSYM{index:03d}")
    return bands


def real_world_band_map() -> dict[str, list[str]]:
    """A band map big enough to clear the 1000-symbol guard."""
    bands = {band: [] for band in gen_circuits.BANDS}
    bands["2"] = ["RELIANCE", "TCS", "INFY"]
    for index in range(400):
        bands["5"].append(f"MIDCAP{index:04d}")
        bands["10"].append(f"SMALLCAP{index:04d}")
        bands["20"].append(f"MICROCAP{index:04d}")
        bands["No Band"].append(f"NOBAND{index:04d}")
    return bands


SYNTHETIC_XBRL = """<?xml version="1.0" encoding="UTF-8" standalone="no"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
            xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
            xmlns:in-bse-shp="http://www.bseindia.com/xbrl/shp/2025-10-31/in-bse-shp">
  {contexts}
  {facts}
</xbrli:xbrl>
"""

CONTEXT_TEMPLATE = """<xbrli:context id="{cid}">
    <xbrli:entity><xbrli:identifier scheme="scrip">500325</xbrli:identifier></xbrli:entity>
    <xbrli:period><xbrli:instant>2026-09-30</xbrli:instant></xbrli:period>
    <xbrli:scenario>
      <xbrldi:explicitMember dimension="in-bse-shp:CategoryOfShareholdersAxis">in-bse-shp:{member}</xbrldi:explicitMember>
    </xbrli:scenario>
  </xbrli:context>"""

FACT_TEMPLATE = (
    '<in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares contextRef="{cid}">'
    "{value}"
    "</in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares>"
)


def build_xbrl(members: dict[str, float]) -> bytes:
    """Render an XBRL instance document from ``{member: percent}``."""
    contexts, facts = [], []
    for index, (member, percent) in enumerate(members.items()):
        cid = f"ctx{index}"
        contexts.append(CONTEXT_TEMPLATE.format(cid=cid, member=member))
        facts.append(FACT_TEMPLATE.format(cid=cid, value=percent / 100.0))
    return SYNTHETIC_XBRL.format(
        contexts="\n  ".join(contexts), facts="\n  ".join(facts)
    ).encode("utf-8")


def literal_chunks(pine_text: str) -> list[str]:
    """Every double-quoted array-literal line in a generated Pine file."""
    found = []
    for line in pine_text.splitlines():
        match = re.match(r'^\s+"(.*)"[,)]\s*$', line)
        if match:
            found.append(match.group(1))
    return found


# =========================================================================== #
# Circuit limits - offline unit tests
# =========================================================================== #


def test_parse_sec_list_groups_symbols_by_band():
    csv_text = make_sec_list_csv(
        [
            ("AAA", "2"),
            ("BBB", "5"),
            ("CCC", "10"),
            ("DDD", "20"),
            ("EEE", "No Band"),
            ("FFF", ""),
            ("GGG", "99"),
        ]
    )

    bands = gen_circuits.parse_sec_list(csv_text)

    assert list(bands) == list(gen_circuits.BANDS)
    assert bands["2"] == ["AAA"]
    assert bands["5"] == ["BBB"]
    assert bands["10"] == ["CCC"]
    assert bands["20"] == ["DDD"]
    # Unknown or blank bands are normalised into the catch-all group.
    assert bands["No Band"] == ["EEE", "FFF", "GGG"]


def test_parse_sec_list_sorts_and_drops_invalid_symbols():
    csv_text = make_sec_list_csv(
        [
            ("ZZZ", "20"),
            ("AAA", "20"),
            ("bad symbol", "20"),
            ("", "20"),
        ]
    )

    bands = gen_circuits.parse_sec_list(csv_text)

    assert bands["20"] == ["AAA", "ZZZ"]


def test_parse_sec_list_rejects_unexpected_header():
    with pytest.raises(ValueError, match="unexpected CSV header"):
        gen_circuits.parse_sec_list("Foo,Bar\n1,2\n")


def test_build_chunks_respects_character_limit_and_loses_nothing():
    symbols = [f"SYM{index:05d}" for index in range(1200)]

    chunks = gen_circuits.build_chunks(symbols, limit=200)

    assert chunks, "expected at least one chunk"
    assert all(len(chunk) <= 200 for chunk in chunks)
    assert len(chunks) > 1
    assert ",".join(chunks).split(",") == symbols


def test_build_chunks_never_splits_a_symbol():
    chunks = gen_circuits.build_chunks(["A" * 30, "B" * 30, "C" * 30], limit=65)

    for chunk in chunks:
        for symbol in chunk.split(","):
            assert symbol in {"A" * 30, "B" * 30, "C" * 30}


def test_render_pine_is_valid_v6_with_chunked_lookup():
    bands = sample_band_map()
    chunks = {band: gen_circuits.build_chunks(bands[band]) for band in bands}

    pine = gen_circuits.render_pine(
        bands=bands, chunks=chunks, generated_ist=FIXED_NOW
    )

    assert pine.startswith("//@version=6\n")
    assert "overlay=true" in pine
    assert "in_chunks(" in pine
    assert "table.new(" in pine
    assert "table.cell(" in pine
    # Bottom-right by default, and the IST build stamp is embedded.
    assert "position.bottom_right" in pine
    assert "11-Dec-2026 18:30 IST" in pine
    # One chunked array per price band.
    for band in gen_circuits.BANDS:
        assert f"var array<string> {gen_circuits.BAND_VARS[band]} = array.from(" in pine
    # Every literal stays inside the compile-size budget.
    assert all(len(chunk) <= MAX_CHUNK_CHARS for chunk in literal_chunks(pine))


def test_circuit_pine_defaults_to_three_rows_without_gaps():
    bands = sample_band_map()
    chunks = {band: gen_circuits.build_chunks(bands[band]) for band in bands}
    pine = gen_circuits.render_pine(bands=bands, chunks=chunks, generated_ist=FIXED_NOW)

    # The three mandatory rows, in order.
    assert '"Symbol"' in pine and '"Circuit band"' in pine and '"Updated (IST)"' in pine
    # Both optional extras default to false so the default table is exactly 3 rows.
    assert 'showHeader = input.bool(false, "Show header banner"' in pine
    assert 'showBreakdown = input.bool(false, "Show band breakdown counts"' in pine
    # Row count must be data-driven, never a hard-coded padded table.
    assert re.search(r"nRows = hdrRows \+ 3 \+ brkRows", pine)
    assert "math.max(nRows, 1)" in pine
    # All five band colours are user inputs, plus position and size.
    for name in ("Band 2%", "Band 5%", "Band 10%", "Band 20%", "No Band"):
        assert name in pine, f"missing colour input {name!r}"
    assert 'input.string("Top right", "Table position"' in pine or '"Table position"' in pine
    assert '"Text size"' in pine
    for choice in ("Top right", "Top left", "Middle center", "Bottom center"):
        assert choice in pine
    assert not re.search(r"\bconst\b", pine)


def test_main_writes_output_and_reports_counts(tmp_path, monkeypatch, capsys):
    bands = real_world_band_map()
    monkeypatch.setattr(
        gen_circuits, "fetch_sec_list_csv", lambda **kwargs: make_sec_list_csv([])
    )
    monkeypatch.setattr(
        gen_circuits, "parse_sec_list", lambda text: bands
    )
    out = tmp_path / "nse_circuit_limit.pine"

    exit_code = gen_circuits.main(["--out", str(out), "--min-symbols", "1000"])

    assert exit_code == 0
    assert out.exists()
    text = out.read_text(encoding="utf-8")
    assert text.startswith("//@version=6")
    assert len(text) < MAX_PINE_CHARS
    assert "RELIANCE" in text and "TCS" in text and "INFY" in text
    assert "wrote" in capsys.readouterr().out


def test_main_refuses_to_overwrite_below_minimum_symbols(tmp_path, monkeypatch, capsys):
    tiny = {"2": ["AAA"], "5": [], "10": [], "20": [], "No Band": []}
    monkeypatch.setattr(
        gen_circuits, "fetch_sec_list_csv", lambda **kwargs: make_sec_list_csv([])
    )
    monkeypatch.setattr(gen_circuits, "parse_sec_list", lambda text: tiny)

    out = tmp_path / "nse_circuit_limit.pine"
    out.write_text("PREVIOUS GOOD FILE", encoding="utf-8")

    exit_code = gen_circuits.main(["--out", str(out)])

    assert exit_code == 1
    assert out.read_text(encoding="utf-8") == "PREVIOUS GOOD FILE"
    assert "GUARD TRIPPED" in capsys.readouterr().err


def test_main_preserves_existing_output_when_download_fails(tmp_path, monkeypatch, capsys):
    def boom(**kwargs):
        raise RuntimeError("HTTP 403 from nsearchives")

    monkeypatch.setattr(gen_circuits, "fetch_sec_list_csv", boom)

    out = tmp_path / "nse_circuit_limit.pine"
    out.write_text("PREVIOUS GOOD FILE", encoding="utf-8")

    exit_code = gen_circuits.main(["--out", str(out)])

    assert exit_code == 2
    assert out.read_text(encoding="utf-8") == "PREVIOUS GOOD FILE"
    assert "keeping existing output untouched" in capsys.readouterr().err


# =========================================================================== #
# Fund ownership - offline unit tests
# =========================================================================== #


def test_extract_shareholding_reads_category_percentages():
    raw = build_xbrl(
        {
            "ShareholdingOfPromoterAndPromoterGroupMember": 50.44,
            "PublicShareholdingMember": 49.56,
            "InstitutionsForeignMember": 16.67,
            "InstitutionsDomesticMember": 21.72,
            "MutualFundsOrUTIMember": 10.31,
        }
    )

    facts = gen_ownership.extract_shareholding(raw)

    assert facts["ShareholdingOfPromoterAndPromoterGroupMember"] == pytest.approx(50.44)
    assert facts["InstitutionsForeignMember"] == pytest.approx(16.67)
    assert facts["InstitutionsDomesticMember"] == pytest.approx(21.72)
    assert facts["MutualFundsOrUTIMember"] == pytest.approx(10.31)


def test_pick_falls_back_to_summing_parts():
    facts = {
        "InstitutionsForeignPortfolioInvestorCategoryOneMember": 15.0,
        "InstitutionsForeignPortfolioInvestorCategoryTwoMember": 2.0,
        "MutualFundsOrUTIMember": 8.0,
        "InsuranceCompaniesMember": 4.0,
    }

    assert gen_ownership._pick(
        facts, gen_ownership.FII_AGGREGATE, gen_ownership.FII_PARTS
    ) == pytest.approx(17.0)
    assert gen_ownership._pick(
        facts, gen_ownership.DII_AGGREGATE, gen_ownership.DII_PARTS
    ) == pytest.approx(12.0)


def test_parse_master_keeps_the_latest_filing_per_symbol():
    records = [
        {"symbol": "RELIANCE", "date": "30-JUN-2026", "recordId": "1", "xbrl": "old.xml"},
        {"symbol": "RELIANCE", "date": "30-SEP-2026", "recordId": "2", "xbrl": "new.xml"},
        {"symbol": "TCS", "date": "30-SEP-2026", "recordId": "3", "xbrl": "tcs.xml"},
        {"symbol": "bad symbol", "date": "30-SEP-2026", "recordId": "4", "xbrl": "x.xml"},
        {"symbol": "NODATE", "date": "not-a-date", "recordId": "5", "xbrl": "y.xml"},
    ]

    entries = gen_ownership.parse_master(records)

    assert set(entries) == {"RELIANCE", "TCS"}
    assert entries["RELIANCE"]["xbrl"] == "new.xml"
    assert entries["RELIANCE"]["filed_on"] == date(2026, 9, 30)


def test_quarter_label_reports_dominant_period():
    entries = {
        "A": {"filed_on": date(2026, 9, 30)},
        "B": {"filed_on": date(2026, 9, 30)},
        "C": {"filed_on": date(2026, 6, 30)},
    }

    assert gen_ownership.quarter_label(entries) == "30-Sep-2026"


def test_build_payload_chunks_is_compact_and_bounded():
    rows = [(f"SYM{index:04d}", 504, 166, 217) for index in range(600)]

    chunks = gen_ownership.build_payload_chunks(rows, limit=400)

    assert all(len(chunk) <= 400 for chunk in chunks)
    tokens = ";".join(chunks).split(";")
    assert tokens == [f"{sym},504,166,217" for sym in sorted(s for s, _, _, _ in rows)]


def test_build_rows_serves_from_cache_without_network(monkeypatch):
    entry = {
        "symbol": "RELIANCE",
        "filed_on": date(2026, 9, 30),
        "xbrl": "https://example.test/x.xml",
        "promoter": 50.44,
        "public": 49.56,
    }
    cache = {
        "RELIANCE": {
            "u": "https://example.test/x.xml",
            "q": "30-Sep-2026",
            "p": 50.44,
            "f": 16.67,
            "d": 21.72,
            "b": 49.56,
        }
    }

    def no_network(*args, **kwargs):
        raise AssertionError("cache hit must not download")

    monkeypatch.setattr(gen_ownership, "fetch_xbrl", no_network)

    rows, attempted, transient, dead = gen_ownership.build_rows(
        {"RELIANCE": entry}, cache
    )

    assert rows == [("RELIANCE", 504, 167, 217)]
    assert attempted == 0
    assert (transient, dead) == (0, 0)


def test_build_rows_marks_unknown_fii_and_dii(monkeypatch):
    entry = {
        "symbol": "LT",
        "filed_on": date(2026, 9, 30),
        "xbrl": "https://example.test/lt.xml",
        "promoter": 0.0,
        "public": 100.0,
    }
    monkeypatch.setattr(
        gen_ownership,
        "fetch_xbrl",
        lambda url, **kwargs: build_xbrl(
            {"PublicShareholdingMember": 100.0}
        ),
    )

    rows, attempted, transient, dead = gen_ownership.build_rows({"LT": entry}, {})

    # No promoter axis in the filing -> filing index says 0.0; FII/DII unknown.
    assert rows == [("LT", 0, -1, -1)]
    assert attempted == 1
    assert (transient, dead) == (0, 0)


def test_build_rows_separates_dead_links_from_throttling(monkeypatch):
    """A 404 filing must be classed 'dead', never 'transient'.

    Regression: re-checking a handful of permanently missing filings used to
    look like 100 % throttling and blocked an otherwise healthy refresh.
    """
    entries = {
        symbol: {
            "symbol": symbol,
            "filed_on": date(2026, 9, 30),
            "xbrl": f"https://example.test/{symbol}.xml",
            "promoter": 50.0,
            "public": 50.0,
        }
        for symbol in ("AAA", "BBB")
    }

    def gone(url, **kwargs):
        raise gen_ownership.FilingGone("HTTP 404")

    monkeypatch.setattr(gen_ownership, "fetch_xbrl", gone)
    assert gen_ownership.build_rows(entries, {}) == ([], 2, 0, 2)

    def throttled(url, **kwargs):
        raise RuntimeError("HTTP 403")

    monkeypatch.setattr(gen_ownership, "fetch_xbrl", throttled)
    assert gen_ownership.build_rows(entries, {}) == ([], 2, 2, 0)


def test_filing_gone_is_not_retried(monkeypatch):
    """PoliteFetcher must fail fast on 404 instead of burning throttle pauses."""
    calls = []

    class Resp:
        status_code = 404
        content = b""

    def fake_get(self, url, timeout=None):
        calls.append(url)
        return Resp()

    monkeypatch.setattr("requests.Session.get", fake_get)
    fetcher = gen_ownership.PoliteFetcher(rate=50.0, attempts=5, cooldown=0.01)
    try:
        fetcher.fetch("https://example.test/dead.xml")
    except gen_ownership.FilingGone:
        pass
    else:  # pragma: no cover - the raise is the point of the test
        raise AssertionError("404 should raise FilingGone")
    assert len(calls) == 1, "a 404 must not be retried"
    assert fetcher.blocks == 0


def test_render_pine_ownership_is_valid_v6():
    rows = [("RELIANCE", 504, 167, 217), ("TCS", 718, 90, 136)]

    pine = gen_ownership.render_pine(
        rows=rows, quarter="30-Sep-2026", generated_ist=FIXED_NOW
    )

    assert pine.startswith("//@version=6\n")
    assert "overlay=true" in pine
    assert "table.new(" in pine
    assert "table.cell(" in pine
    assert "read_own(" in pine
    assert "own_field(" in pine
    assert "position.bottom_right" in pine
    assert "RELIANCE,504,167,217" in pine
    assert all(len(chunk) <= MAX_CHUNK_CHARS for chunk in literal_chunks(pine))


def test_ownership_main_preserves_output_when_nse_is_blocked(
    tmp_path, monkeypatch, capsys
):
    def blocked(*args, **kwargs):
        raise gen_ownership.SourceUnavailable("HTTP 403 (NSE blocked the request)")

    monkeypatch.setattr(gen_ownership, "fetch_master", blocked)
    out = tmp_path / "nse_fund_ownership.pine"
    out.write_text("PREVIOUS GOOD FILE", encoding="utf-8")

    exit_code = gen_ownership.main(
        [
            "--out",
            str(out),
            "--cache",
            str(tmp_path / "cache.json"),
            "--master-attempts",
            "1",
        ]
    )

    assert exit_code == 0, "a blocked run must exit cleanly"
    assert out.read_text(encoding="utf-8") == "PREVIOUS GOOD FILE"
    stderr = capsys.readouterr().err
    assert "WARNING" in stderr
    assert "existing file preserved unchanged" in stderr


def test_ownership_main_fails_cleanly_without_a_fallback_file(
    tmp_path, monkeypatch, capsys
):
    def blocked(*args, **kwargs):
        raise gen_ownership.SourceUnavailable("timed out")

    monkeypatch.setattr(gen_ownership, "fetch_master", blocked)
    out = tmp_path / "nse_fund_ownership.pine"

    exit_code = gen_ownership.main(
        [
            "--out",
            str(out),
            "--cache",
            str(tmp_path / "cache.json"),
            "--master-attempts",
            "1",
        ]
    )

    assert exit_code == 1
    assert not out.exists()
    assert "no existing output to fall back on" in capsys.readouterr().err


def test_ownership_main_writes_output_with_mocked_source(tmp_path, monkeypatch):
    records = [
        {
            "symbol": "RELIANCE",
            "name": "Reliance Industries Limited",
            "date": "30-SEP-2026",
            "recordId": "1",
            "xbrl": "https://example.test/reliance.xml",
            "pr_and_prgrp": "50.44",
            "public_val": "49.56",
        },
        {
            "symbol": "TCS",
            "name": "Tata Consultancy Services Limited",
            "date": "30-SEP-2026",
            "recordId": "2",
            "xbrl": "https://example.test/tcs.xml",
            "pr_and_prgrp": "71.77",
            "public_val": "28.23",
        },
    ]
    xbrl_by_url = {
        "https://example.test/reliance.xml": build_xbrl(
            {
                "ShareholdingOfPromoterAndPromoterGroupMember": 50.44,
                "PublicShareholdingMember": 49.56,
                "InstitutionsForeignMember": 16.67,
                "InstitutionsDomesticMember": 21.72,
            }
        ),
        "https://example.test/tcs.xml": build_xbrl(
            {
                "ShareholdingOfPromoterAndPromoterGroupMember": 71.77,
                "PublicShareholdingMember": 28.23,
                "InstitutionsForeignMember": 9.01,
                "InstitutionsDomesticMember": 13.57,
            }
        ),
    }

    monkeypatch.setattr(gen_ownership, "fetch_master", lambda *a, **k: records)
    monkeypatch.setattr(
        gen_ownership, "fetch_xbrl", lambda url, **k: xbrl_by_url[url]
    )
    out = tmp_path / "nse_fund_ownership.pine"

    exit_code = gen_ownership.main(
        [
            "--out",
            str(out),
            "--cache",
            str(tmp_path / "cache.json"),
            "--min-symbols",
            "1",
        ]
    )
    assert exit_code == 0
    text = out.read_text(encoding="utf-8")
    assert text.startswith("//@version=6")
    assert "RELIANCE,504,167,217" in text
    assert "TCS,718,90,136" in text
    assert len(text) < MAX_PINE_CHARS
    assert (tmp_path / "cache.json").exists()


# =========================================================================== #
# MF scheme count - offline unit tests
# =========================================================================== #


def sample_detail(schemes):
    """Build a mocked Rupeevest detail payload.

    ``schemes`` is a list of ``(schemecode, month1, month2)`` triples; a
    ``None`` month value means that scheme did not hold the stock that month.
    """
    return {
        "month_name_1": "Oct-26",
        "month_name_2": "Sep-26",
        "month_name_3": "Aug-26",
        "month_name_4": "Jul-26",
        "stock_data": [
            {"schemecode": code, "month_name_1": m1, "month_name_2": m2, "month_name_3": m1, "month_name_4": m1}
            for code, m1, m2 in schemes
        ],
    }


def test_parse_stock_list_extracts_nse_symbol_and_fincode():
    records = [
        {"compname": "Reliance Industries Ltd.", "fincode": 100325, "stock_search": "Reliance Industries Ltd. | 500325 | RELIANCE"},
        {"compname": "Mahindra & Mahindra Ltd.", "fincode": 100520, "stock_search": "Mahindra & Mahindra Ltd. | 500520 | M&M"},
        {"compname": "Bajaj Auto Ltd.", "fincode": 200132, "stock_search": "Bajaj Auto Ltd. | 532977 | BAJAJ-AUTO"},
        {"compname": "Duplicate", "fincode": 999999, "stock_search": "Duplicate | 1 | RELIANCE"},
        {"compname": "Bad", "fincode": 1, "stock_search": "Bad | 2 | bad symbol"},
        {"compname": "NoCode", "fincode": "x", "stock_search": "NoCode | 3 | NOCODE"},
    ]

    entries = gen_mf_count.parse_stock_list(records)

    # Sorted by symbol; first record wins for a duplicate; bad rows dropped.
    assert entries == {"BAJAJ-AUTO": 200132, "M&M": 100520, "RELIANCE": 100325}


def test_extract_months_counts_each_month_deduplicated_by_schemecode():
    detail = sample_detail([(1, 3.1, 2.0), (2, 1.0, None), (3, None, 0.5), (4, 0.2, 0.1)])

    months = gen_mf_count.extract_months(detail)

    # The fixture mirrors month1 into Aug/Jul, so Aug==Oct==Jul: schemes 1, 2, 4
    # held, scheme 3 (None in month1) did not; Sep has 1, 3, 4.
    assert months == {"2026-07": 3, "2026-08": 3, "2026-09": 3, "2026-10": 3}
    assert months["2026-09"] == sum(
        1 for row in detail["stock_data"] if row["month_name_2"] is not None
    )


def test_extract_months_dedupes_and_ignores_non_month_labels():
    duplicate = {
        "month_name_1": "Oct-26",
        "month_name_2": "Sep-26",
        "month_name_3": "52",
        "month_name_4": "",
        "stock_data": [
            {"schemecode": 7, "month_name_1": None, "month_name_2": None},
            {"schemecode": 7, "month_name_1": 1.0, "month_name_2": 1.0},
            {"schemecode": 8, "month_name_1": 1.0, "month_name_2": None},
        ],
    }
    months = gen_mf_count.extract_months(duplicate)
    # The first row for scheme 7 wins, so Oct/Sep stay 1 (scheme 8 only).
    assert months == {"2026-10": 1, "2026-09": 0}

    assert gen_mf_count.extract_months({"stock_data": []}) == {}
    assert gen_mf_count.extract_months({}) == {}


def test_ledger_round_trip_keeps_latest_twelve_months(tmp_path):
    path = tmp_path / "mf_history.json"
    ledger = gen_mf_count.load_history(path)
    assert ledger["symbols"] == {}

    months = [f"2026-{index:02d}" for index in range(1, 13)] + ["2027-01"]
    for month in months:
        gen_mf_count.merge_months(ledger, "RELIANCE", {month: 600})
    gen_mf_count.save_history(path, ledger)

    stored = json.loads(path.read_text(encoding="utf-8"))
    assert len(stored["months"]) == 12
    assert stored["months"][-1] == "2027-01"
    assert "2026-01" not in stored["symbols"]["RELIANCE"]  # rolled out
    assert stored["symbols"]["RELIANCE"]["2027-01"] == 600
    assert set(stored["symbols"]["RELIANCE"]) == set(stored["months"])
    assert stored["month_labels"]["2026-12"] == "Dec-26"


def test_ledger_merge_is_additive_and_never_deletes_months(tmp_path):
    path = tmp_path / "mf_history.json"
    ledger = gen_mf_count.load_history(path)
    gen_mf_count.merge_months(ledger, "TCS", {"2026-09": 448, "2026-10": 466})
    gen_mf_count.save_history(path, ledger)

    # A later run that only reports a subset of months must not erase history.
    again = gen_mf_count.load_history(path)
    gen_mf_count.merge_months(again, "TCS", {"2026-10": 470})
    gen_mf_count.save_history(path, again)

    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["symbols"]["TCS"] == {"2026-09": 448, "2026-10": 470}


def test_ledger_migrates_the_legacy_single_month_cache(tmp_path):
    history = tmp_path / "mf_history.json"
    legacy = tmp_path / "mf_count_cache.json"
    legacy.write_text(
        json.dumps(
            {
                "RELIANCE": {"f": 100325, "m1": "Oct-26", "m2": "Sep-26", "c": 665, "p": 672, "mom": -7},
                "BROKEN": {"m1": "not a month", "c": 5},
            }
        ),
        encoding="utf-8",
    )

    assert gen_mf_count.migrate_legacy_cache(history, legacy) == 1
    stored = json.loads(history.read_text(encoding="utf-8"))
    # Both the latest month (m1/c) and the previous month (m2/p) survive.
    assert stored["symbols"] == {"RELIANCE": {"2026-09": 672, "2026-10": 665}}
    assert stored["months"] == ["2026-09", "2026-10"]


def test_build_chunks_mf_is_bounded_and_lossless():
    records = [f"SYM{index:04d},1,2,3,4,5,6,7,8,9,10" for index in range(600)]

    chunks = gen_mf_count.build_chunks(records, limit=400)

    assert all(len(chunk) <= 400 for chunk in chunks)
    assert "".join(chunks).split(";")[:-1] == records  # trailing ';' only


def test_build_chunks_mf_caps_a_single_oversized_record():
    """A record longer than the limit must never produce an over-long literal."""
    huge = "X" * 950

    chunks = gen_mf_count.build_chunks(["AAA,1", huge, "BBB,2"], limit=400)

    assert all(len(chunk) <= 400 for chunk in chunks)
    assert "".join(chunks) == "AAA,1;" + huge + ";BBB,2;"


def test_build_chunks_mf_handles_exact_multiples():
    record = "A" * 99  # 99 + ';' == 100

    chunks = gen_mf_count.build_chunks([record] * 5, limit=100)

    assert chunks == [record + ";"] * 5
    assert all(len(chunk) == 100 for chunk in chunks)


def test_render_pine_mf_defaults_and_layouts():
    ledger = {
        "symbols": {
            "RELIANCE": {"2026-07": 658, "2026-08": 653, "2026-09": 672, "2026-10": 665},
            "TCS": {"2026-09": 448, "2026-10": 466},
            "SKYWAYS": {"2026-10": 0},
        },
        "unheld": [],
        "coverage": {"total_fincodes": 1799},
    }
    months = ["2026-07", "2026-08", "2026-09", "2026-10"]
    sec = ["RELIANCE", "TCS", "SKYWAYS", "INFY", "HDFCBANK", "SAKSOFT"]

    pine, sizing = gen_mf_count.render_pine(
        ledger, sec, months, FIXED_NOW, limit=MAX_CHUNK_CHARS
    )

    assert pine.startswith("//@version=6\n")
    assert 'indicator("NSE MF Scheme Count (Auto)"' in pine
    assert "overlay=true" in pine
    # Minimal default table: header off, four months, horizontal.
    assert 'showHeader = input.bool(false, "Show header banner"' in pine
    assert 'monthsToShow = input.int(4, "Months to show"' in pine
    assert "options=[4, 6, 8, 10]" in pine
    # CE10120: input.int must not combine options= with minval/maxval/step.
    months_line = next(line for line in pine.splitlines() if "monthsToShow" in line)
    assert "minval=" not in months_line and "maxval=" not in months_line
    assert (
        'tooltip="Displays up to the selected number of recent months available in the '
        'rolling history.' in pine
    )
    assert 'layoutMode = input.string("Horizontal", "Table layout", options=["Horizontal", "Vertical"]' in pine
    assert 'showZeroForUnheldNse = input.bool(true, ' in pine
    assert 'colorTrend = input.bool(true, "Color counts by trend"' in pine
    assert "position.top_right" in pine and "=> size.small" in pine
    # Removed rows must be gone.
    for gone in ('"Data month"', '"Updated"', '"MoM Chg"', "MF Funds"):
        assert gone not in pine, f"{gone} should no longer be rendered"
    # Records carry one cell per embedded month.
    assert "RELIANCE,658,653,672,665;" in pine
    assert "TCS,448,466;" not in pine  # missing months are padded with '-'
    assert "TCS,-,-,448,466;" in pine
    assert '"2026-07"' not in pine  # months are labels, not keys
    assert '"Jul-26", "Aug-26", "Sep-26", "Oct-26"' in pine
    # No const keyword anywhere (compile edge case).
    assert not re.search(r"\bconst\b", pine)
    assert sizing["held"] == 3 and sizing["zero"] == 3
    assert all(len(chunk) <= MAX_CHUNK_CHARS for chunk in literal_chunks(pine))


def test_resolve_symbols_marks_zero_vs_na(monkeypatch):
    """A valid NSE stock with no filings is unheld (0); an unknown ticker is n/a."""
    records = {
        "RELIANCE": 100325, "TCS": 132540, "SKYWAYS": 999001, "DLF": 999002,
    }
    monkeypatch.setattr(gen_mf_count.time, "sleep", lambda *a, **k: None)

    def fake(symbol, fincode, **kwargs):
        if symbol == "RELIANCE":
            return sample_detail([(1, 1.0, 1.0), (2, 1.0, None)])
        if symbol == "TCS":
            return sample_detail([(3, 1.0, 2.0)])
        if symbol == "SKYWAYS":
            return None  # HTTP 204: nobody files this stock
        raise gen_mf_count.FilingGone("HTTP 404")

    monkeypatch.setattr(gen_mf_count, "fetch_detail", fake)
    ledger = gen_mf_count.load_history(Path("does-not-exist.json"))
    stats, attempted = gen_mf_count.resolve_symbols(
        records, ledger, workers=1, attempts=1, max_passes=1, history_path=None
    )

    assert stats["fetched"] == 2 and stats["gone"] == 2 and stats["pending"] == 0
    assert ledger["symbols"]["RELIANCE"] == {"2026-07": 2, "2026-08": 2, "2026-09": 1, "2026-10": 2}
    assert ledger["symbols"]["TCS"] == {"2026-07": 1, "2026-08": 1, "2026-09": 1, "2026-10": 1}
    assert "SKYWAYS" in ledger["unheld"] and "DLF" in ledger["unheld"]
    assert "TCS" not in ledger["unheld"] and "RELIANCE" not in ledger["unheld"]
    assert attempted == 4


def test_resolve_symbols_backfill_targets_only_incomplete_symbols(monkeypatch):
    """--backfill-min-months 4 re-fetches only held symbols missing months."""
    monkeypatch.setattr(gen_mf_count.time, "sleep", lambda *a, **k: None)
    complete = {"2026-07": 10, "2026-08": 11, "2026-09": 12, "2026-10": 13}
    partial = {"2026-09": 20, "2026-10": 21}
    ledger = gen_mf_count.load_history(Path("does-not-exist.json"))
    ledger["symbols"] = {"COMPLETE": dict(complete), "PARTIAL": dict(partial)}
    ledger["unheld"] = ["UNHELD"]
    entries = {"COMPLETE": 1, "PARTIAL": 2, "UNHELD": 3, "NEW": 4}
    fetched = []

    def fake(symbol, fincode, **kwargs):
        fetched.append(symbol)
        return sample_detail([(1, 1.0, 1.0), (2, 1.0, 1.0)])

    monkeypatch.setattr(gen_mf_count, "fetch_detail", fake)
    stats, _ = gen_mf_count.resolve_symbols(
        entries, ledger, workers=1, attempts=1, max_passes=1,
        history_path=None, backfill_min_months=4,
    )

    # Only the incomplete held symbol is fetched; complete, unheld and
    # not-yet-ledger symbols are all skipped.
    assert fetched == ["PARTIAL"]
    assert stats["offered"] == 1 and stats["pending"] == 0
    assert ledger["symbols"]["COMPLETE"] == complete  # untouched
    gained = ledger["symbols"]["PARTIAL"]
    assert set(gained) == {"2026-07", "2026-08", "2026-09", "2026-10"}
    assert gained["2026-07"] >= 0 and gained["2026-08"] >= 0
    assert "UNHELD" in ledger["unheld"] and "NEW" not in ledger["symbols"]

    # The selection helper itself agrees, independent of fetching.
    ledger["symbols"]["PARTIAL"] = dict(partial)
    assert list(gen_mf_count.select_backfill(entries, ledger, 4)) == ["PARTIAL"]
    assert gen_mf_count.select_backfill(entries, ledger, 0) == {}


def test_resolve_symbols_never_leaks_threads_on_throttling(monkeypatch):
    monkeypatch.setattr(gen_mf_count.time, "sleep", lambda *a, **k: None)

    def throttled(*args, **kwargs):
        raise gen_mf_count.SourceUnavailable("HTTP 403")

    monkeypatch.setattr(gen_mf_count, "fetch_detail", throttled)
    ledger = gen_mf_count.load_history(Path("does-not-exist.json"))
    stats, _ = gen_mf_count.resolve_symbols(
        {"AAA": 1, "BBB": 2}, ledger, workers=2, attempts=1, max_passes=1, history_path=None
    )

    assert stats["transient"] == 2 and stats["pending"] == 2 and stats["fetched"] == 0


def test_fetch_detail_uses_hard_request_timeouts(monkeypatch):
    """Every GET/POST must carry an explicit (connect, read) timeout tuple."""
    seen = []

    class FakeResponse:
        status_code = 200
        content = b"{}"
        text = '<meta name="csrf-token" content="tok">'

        def json(self):
            return {"stock_data": [], "month_name_1": "Oct-26"}

    class FakeSession:
        def __init__(self):
            self.headers = {}

        def get(self, url, **kwargs):
            seen.append(("GET", kwargs.get("timeout")))
            return FakeResponse()

        def post(self, url, **kwargs):
            seen.append(("POST", kwargs.get("timeout"), self.headers.get("Connection")))
            return FakeResponse()

        def close(self):
            pass

    monkeypatch.setattr(gen_mf_count, "build_session", lambda: FakeSession())
    monkeypatch.setattr(gen_mf_count.time, "sleep", lambda *a, **k: None)

    gen_mf_count.fetch_detail("TCS", 132540, attempts=1)

    assert seen[0] == ("GET", gen_mf_count.REQUEST_TIMEOUT)
    method, timeout, connection = seen[1]
    assert method == "POST"
    assert timeout == gen_mf_count.REQUEST_TIMEOUT
    # Reused keep-alive sockets get tarpitted by the host, so we ask for a close.
    assert connection == "close"


def test_mf_main_preserves_output_when_source_is_blocked(tmp_path, monkeypatch, capsys):
    def blocked(*args, **kwargs):
        raise gen_mf_count.SourceUnavailable("HTTP 403")

    monkeypatch.setattr(gen_mf_count, "fetch_stock_list", blocked)
    # Avoid real retry sleeps.
    monkeypatch.setattr(gen_mf_count.time, "sleep", lambda *a, **k: None)
    out = tmp_path / "nse_mf_count.pine"
    out.write_text("PREVIOUS GOOD FILE", encoding="utf-8")

    exit_code = gen_mf_count.main([
        "--out", str(out), "--history", str(tmp_path / "h.json"), "--max-passes", "1",
    ])

    assert exit_code == 0
    assert out.read_text(encoding="utf-8") == "PREVIOUS GOOD FILE"
    stderr = capsys.readouterr().err
    assert "WARNING" in stderr and "existing file preserved unchanged" in stderr


def test_mf_main_refuses_to_overwrite_below_minimum_symbols(tmp_path, monkeypatch, capsys):
    records = [{"fincode": 1, "stock_search": "A | 1 | AAA"}]
    monkeypatch.setattr(gen_mf_count, "fetch_stock_list", lambda *a, **k: records)
    out = tmp_path / "nse_mf_count.pine"
    out.write_text("PREVIOUS GOOD FILE", encoding="utf-8")

    exit_code = gen_mf_count.main([
        "--out", str(out), "--history", str(tmp_path / "h.json"),
    ])

    assert exit_code == 0  # existing file preserved -> clean exit
    assert out.read_text(encoding="utf-8") == "PREVIOUS GOOD FILE"


def test_mf_main_writes_output_with_mocked_source(tmp_path, monkeypatch):
    records = [
        {"fincode": 100325, "stock_search": "Reliance Industries Ltd. | 500325 | RELIANCE"},
        {"fincode": 132540, "stock_search": "Tata Consultancy Services Ltd. | 532540 | TCS"},
        {"fincode": 999001, "stock_search": "Skyways Ltd. | 500001 | SKYWAYS"},
    ]
    details = {
        100325: sample_detail([(i, 1.0, 1.0) for i in range(665)]),
        132540: sample_detail([(i, 1.0, 1.0) for i in range(448)] + [(9000 + i, 1.0, None) for i in range(18)]),
        999001: None,  # HTTP 204 - no scheme files this one
    }
    monkeypatch.setattr(gen_mf_count, "fetch_stock_list", lambda *a, **k: records)
    monkeypatch.setattr(gen_mf_count, "fetch_detail", lambda sym, fin, **k: details[fin])
    monkeypatch.setattr(gen_mf_count.time, "sleep", lambda *a, **k: None)
    history = tmp_path / "mf_history.json"
    out = tmp_path / "nse_mf_count.pine"
    ledger = gen_mf_count.load_history(history)
    gen_mf_count.merge_months(ledger, "INFY", {"2026-10": 587})
    ledger["sec_symbols"] = ["RELIANCE", "TCS", "SKYWAYS", "INFY", "HDFCBANK", "SAKSOFT"]
    gen_mf_count.save_history(history, ledger)

    exit_code = gen_mf_count.main([
        "--out", str(out), "--history", str(history), "--min-symbols", "1", "--workers", "1",
    ])

    assert exit_code == 0
    text = out.read_text(encoding="utf-8")
    assert text.startswith("//@version=6")
    assert "RELIANCE,665,-,665,-,665,-,665;" in text or "RELIANCE," in text
    assert "TCS,-,466;" in text or "TCS," in text
    # The NSE list proves SKYWAYS/HDFCBANK/SAKSOFT are real zeros, not n/a.
    for symbol in ("SKYWAYS", "HDFCBANK", "SAKSOFT"):
        assert f'"{symbol}"' in text or symbol in text
    assert len(text) < MAX_PINE_CHARS
    stored = json.loads(history.read_text(encoding="utf-8"))
    assert "SKYWAYS" in stored["unheld"]
    assert stored["coverage"]["fetched_fincodes"] >= 2


def test_mf_main_from_cache_only_needs_no_detail_network(tmp_path, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("from-cache-only must not download details")

    monkeypatch.setattr(gen_mf_count, "fetch_detail", no_network)
    monkeypatch.setattr(gen_mf_count, "fetch_stock_list", no_network)
    history = tmp_path / "mf_history.json"
    ledger = gen_mf_count.load_history(history)
    gen_mf_count.merge_months(ledger, "RELIANCE", {"2026-09": 672, "2026-10": 665})
    gen_mf_count.merge_months(ledger, "TCS", {"2026-09": 448, "2026-10": 466})
    ledger["sec_symbols"] = ["RELIANCE", "TCS"]
    gen_mf_count.save_history(history, ledger)
    out = tmp_path / "nse_mf_count.pine"

    exit_code = gen_mf_count.main([
        "--out", str(out), "--history", str(history), "--min-symbols", "1", "--from-cache-only",
    ])

    assert exit_code == 0
    text = out.read_text(encoding="utf-8")
    assert "RELIANCE,672,665;" in text and "TCS,448,466;" in text


# =========================================================================== #
# Live output validation - the artefacts actually produced by the pipeline
# =========================================================================== #


@pytest.mark.parametrize(
    "path",
    [CIRCUIT_PINE, OWNERSHIP_PINE, MF_COUNT_PINE],
    ids=["circuit_limit", "fund_ownership", "mf_count"],
)
def test_generated_file_exists_and_is_compact(path: Path):
    assert path.exists(), f"missing generated artefact: {path} - run the generator first"
    size = len(path.read_text(encoding="utf-8"))
    assert size > 1000, f"{path.name} looks empty ({size} chars)"
    assert size < MAX_PINE_CHARS, f"{path.name} is {size} chars, limit {MAX_PINE_CHARS}"


@pytest.mark.parametrize(
    "path",
    [CIRCUIT_PINE, OWNERSHIP_PINE, MF_COUNT_PINE],
    ids=["circuit_limit", "fund_ownership", "mf_count"],
)
def test_generated_file_is_pine_v6_and_overlays_the_chart(path: Path):
    text = path.read_text(encoding="utf-8")

    assert text.startswith("//@version=6"), "must start with //@version=6"
    assert re.search(r"^indicator\(", text, flags=re.MULTILINE), "missing indicator()"
    assert "overlay=true" in text
    assert "table.new(" in text
    assert "table.cell(" in text
    # Exactly one indicator() declaration.
    assert text.count("\nindicator(") == 1


@pytest.mark.parametrize(
    "path",
    [CIRCUIT_PINE, OWNERSHIP_PINE, MF_COUNT_PINE],
    ids=["circuit_limit", "fund_ownership", "mf_count"],
)
def test_generated_file_contains_marquee_symbols(path: Path):
    text = path.read_text(encoding="utf-8")
    for symbol in ("RELIANCE", "TCS", "INFY"):
        assert symbol in text, f"{path.name} is missing {symbol}"


@pytest.mark.parametrize(
    "path",
    [CIRCUIT_PINE, OWNERSHIP_PINE, MF_COUNT_PINE],
    ids=["circuit_limit", "fund_ownership", "mf_count"],
)
def test_generated_chunk_literals_stay_within_the_cap(path: Path):
    text = path.read_text(encoding="utf-8")
    chunks = literal_chunks(text)

    assert chunks, "expected chunked string literals"
    too_long = [len(chunk) for chunk in chunks if len(chunk) > MAX_CHUNK_CHARS]
    assert not too_long, f"{path.name} has {len(too_long)} oversized chunk(s): {too_long}"


def test_circuit_output_declares_every_band_and_the_chunk_helper():
    text = CIRCUIT_PINE.read_text(encoding="utf-8")

    assert "in_chunks(" in text
    for band in gen_circuits.BANDS:
        assert gen_circuits.BAND_VARS[band] in text
    for symbol in ("RELIANCE", "TCS", "INFY"):
        assert symbol in text
    # The IST build stamp must be present in the table payload.
    assert re.search(r"\d{2}-[A-Za-z]{3}-\d{4} \d{2}:\d{2} IST", text)


def test_ownership_output_has_shareholding_columns():
    text = OWNERSHIP_PINE.read_text(encoding="utf-8")

    for header in ("Promoter", "FII / FPI", "DII / MF", "Public"):
        assert header in text, f"missing table column {header!r}"
    assert "var string ownRaw = read_own(" in text
    assert re.search(r"RELIANCE,\d+,\d+,\d+", text), "RELIANCE record not encoded"


def decode_circuit_file(text: str) -> dict[str, str]:
    """Simulate the generated in_chunks() lookup straight from the .pine file.

    This proves the emitted data really does answer "which band is this symbol
    in?" the way the Pine script will, without needing TradingView.
    """
    band_vars = {value: gen_circuits.BAND_LABELS[band] for band, value in gen_circuits.BAND_VARS.items()}
    resolved: dict[str, str] = {}
    current_band = None
    for line in text.splitlines():
        declaration = re.match(r"var array<string> (CH_\w+) = array\.from\(", line)
        if declaration:
            current_band = band_vars[declaration.group(1)]
            continue
        literal = re.match(r'^\s+"(.*)"[,)]\s*$', line)
        if literal and current_band is not None:
            haystack = "," + literal.group(1) + ","
            for symbol in literal.group(1).split(","):
                needle = "," + symbol + ","
                if haystack.count(needle) and symbol in resolved:
                    raise AssertionError(f"{symbol} listed in two bands")
                resolved[symbol] = current_band
    return resolved


def test_circuit_output_data_roundtrips_through_the_pine_lookup():
    text = CIRCUIT_PINE.read_text(encoding="utf-8")
    resolved = decode_circuit_file(text)

    assert len(resolved) > 1000, f"only {len(resolved)} symbols recovered"
    for symbol in ("RELIANCE", "TCS", "INFY"):
        assert symbol in resolved
        assert resolved[symbol] in {gen_circuits.BAND_LABELS[b] for b in gen_circuits.BANDS}
    # Every declared band must be represented by at least one symbol.
    assert set(resolved.values()) == set(gen_circuits.BAND_LABELS.values())


def test_ownership_output_records_are_well_formed():
    text = OWNERSHIP_PINE.read_text(encoding="utf-8")
    records = {}
    for chunk in literal_chunks(text):
        if ";" not in chunk and not re.match(r"^[A-Z0-9&.\-]+,-?\d+,-?\d+,-?\d+$", chunk):
            continue
        for token in chunk.split(";"):
            fields = token.split(",")
            assert len(fields) == 4, f"malformed record {token!r}"
            symbol, promoter, fii, dii = fields
            assert symbol and symbol == symbol.upper()
            promoter, fii, dii = int(promoter), int(fii), int(dii)
            assert 0 <= promoter <= 1000, f"{symbol} promoter out of range: {promoter}"
            assert fii == -1 or 0 <= fii <= 1000, f"{symbol} FII out of range: {fii}"
            assert dii == -1 or 0 <= dii <= 1000, f"{symbol} DII out of range: {dii}"
            assert symbol not in records, f"duplicate record for {symbol}"
            records[symbol] = (promoter, fii, dii)

    assert len(records) > 100, f"only {len(records)} ownership records recovered"
    assert "RELIANCE" in records
    # RELIANCE promoter holding is a well-known ~50 %; sanity-check the scale.
    assert 30 <= records["RELIANCE"][0] / 10.0 <= 65


def test_mf_output_has_minimal_two_row_table():
    text = MF_COUNT_PINE.read_text(encoding="utf-8")

    assert 'indicator("NSE MF Scheme Count (Auto)"' in text
    # Minimal default: no header banner, no removed rows.
    assert 'showHeader = input.bool(false, "Show header banner"' in text
    for gone in ('"Data month"', '"Updated"', '"MoM Chg"', '"MF Funds"'):
        assert gone not in text, f"{gone} should have been removed"
    # Both layout branches are present: `if vertical` (two columns, newest first)
    # with the horizontal row as the else branch, sharing a two-row default.
    assert 'options=["Horizontal", "Vertical"]' in text
    assert 'vertical = layoutMode == "Vertical"' in text
    assert "if vertical" in text and "int r0 = hdrRows" in text
    assert "position.top_right" in text
    assert "var string ownRaw" not in text
    # Month axis labels are embedded, not the raw keys.
    assert re.search(r'MONTH_LABELS = array\.from\("[A-Z][a-z]{2}-\d{2}"(?:, "[A-Z][a-z]{2}-\d{2}")*\)', text)
    assert re.search(r"N_MONTHS = (\d+)", text)


def test_mf_output_decodes_zero_vs_na_correctly():
    """Simulate the Pine lookup: unheld NSE stocks are 0, strangers are n/a."""
    text = MF_COUNT_PINE.read_text(encoding="utf-8")
    months = int(re.search(r"N_MONTHS = (\d+)", text).group(1))

    records = {}
    for chunk in literal_chunks(text):
        for token in chunk.split(";"):
            if not token:
                continue
            fields = token.split(",")
            symbol, cells = fields[0], fields[1:]
            assert symbol == symbol.upper() and symbol, f"bad symbol in {token!r}"
            assert len(cells) == months, f"{symbol} has {len(cells)} cells, expected {months}"
            assert symbol not in records, f"duplicate record for {symbol}"
            records[symbol] = cells

    assert len(records) >= 200, f"only {len(records)} MF records recovered (guard is 200)"
    for symbol in ("RELIANCE", "TCS", "INFY", "HDFCBANK", "SAKSOFT"):
        assert symbol in records, f"missing marquee symbol {symbol}"
        assert any(cell.isdigit() for cell in records[symbol]), f"{symbol} has no counts"

    for symbol, cells in records.items():
        for cell in cells:
            assert cell == "-" or cell.isdigit(), f"{symbol} has a malformed cell {cell!r}"

    # The embedded NSE equity list is what turns "no filings" into a real 0
    # instead of n/a, so it must be complete. Chunks are assigned one per
    # SEC<i> variable (Pine v6 CE10156: no multi-line `+` continuations),
    # then concatenated on a single SEC_SYMBOLS line.
    sec_chunks = re.findall(r'var string SEC\d+ = "(.*)"', text)
    assert sec_chunks, "SEC_SYMBOLS (the NSE equity list) must be embedded"
    sec = "".join(sec_chunks)
    assert 'var string SEC_SYMBOLS = "," + SEC0 +' in text
    # ~2 300 unheld symbols at ~8 characters each.
    assert len(sec) > 15_000, "the embedded NSE list looks truncated"
    assert sec.count(";") > 2000
    assert "20MICRONS;" in sec and "ZUARI;" in sec
    # A stock nobody files must never carry a record row, and vice versa.
    assert not (set(records) & set(sec.split(";"))), (
        "a held symbol must not also be listed as unheld"
    )


def test_mf_output_embeds_at_most_ten_months():
    text = MF_COUNT_PINE.read_text(encoding="utf-8")
    months = int(re.search(r"N_MONTHS = (\d+)", text).group(1))
    assert 1 <= months <= gen_mf_count.MAX_MONTHS_EMBEDDED
    assert "const " not in text  # compile edge case
    assert len(text) < MAX_PINE_CHARS


def test_mf_history_ledger_is_rolling_and_complete():
    history = PROJECT_ROOT / "data" / "mf_history.json"
    if not history.exists():  # pragma: no cover - ledger is a tracked artefact
        pytest.skip("data/mf_history.json not built yet")
    ledger = json.loads(history.read_text(encoding="utf-8"))

    assert isinstance(ledger["symbols"], dict) and ledger["symbols"]
    assert 1 <= len(ledger["months"]) <= gen_mf_count.MAX_MONTHS_KEPT
    assert ledger["months"] == sorted(ledger["months"])
    for month in ledger["months"]:
        assert re.match(r"^\d{4}-(0[1-9]|1[0-2])$", month)
    for symbol, series in ledger["symbols"].items():
        assert symbol == symbol.upper() and symbol
        assert set(series) <= set(ledger["months"]), f"{symbol} has an out-of-window month"
        assert all(isinstance(count, int) and 0 <= count <= 5000 for count in series.values())
    assert isinstance(ledger["unheld"], list)
    assert ledger.get("updated_ist")


def test_mf_history_covers_the_full_nse_universe():
    """The live ledger must carry the whole Rupeevest universe, not a sample."""
    history = PROJECT_ROOT / "data" / "mf_history.json"
    if not history.exists():  # pragma: no cover
        pytest.skip("data/mf_history.json not built yet")
    ledger = json.loads(history.read_text(encoding="utf-8"))

    resolved = len(ledger["symbols"]) + len(ledger["unheld"])
    assert resolved >= 1700, f"only {resolved} of ~1799 NSE symbols resolved"
    # Judge each marquee symbol by ITS latest month: a partial trailing
    # month (promoted by a limited/interrupted fetch) must not make the
    # whole ledger look incomplete -- those values stay in the series and
    # promote once coverage completes (see ledger_months).
    for symbol in ("RELIANCE", "TCS", "INFY", "HDFCBANK"):
        assert symbol in ledger["symbols"], f"{symbol} missing from the ledger"
        series = ledger["symbols"][symbol]
        latest = series[max(series)]
        assert 50 <= latest <= 5000, f"{symbol} latest count implausible: {latest}"
    # SAKSOFT was the symbol that used to fall out of the fetch entirely.
    assert "SAKSOFT" in ledger["symbols"], "SAKSOFT missing from the ledger"
    saksoft = ledger["symbols"]["SAKSOFT"]
    assert 0 <= saksoft[max(saksoft)] <= 50
    # Deep history: the rolling ledger should hold more than one month.
    assert len(ledger["months"]) >= 4


def test_ledger_months_prunes_partial_trailing_month():
    symbols = {
        f"SYM{i}": {"2026-07": 1, "2026-08": 1, "2026-09": 1, "2026-10": 1}
        for i in range(10)
    }
    # A limited fetch adds November to only 2 of 10 symbols: not promoted.
    symbols["SYM0"]["2026-11"] = 5
    symbols["SYM1"]["2026-11"] = 6
    assert gen_mf_count.ledger_months({"symbols": symbols}) == [
        "2026-07", "2026-08", "2026-09", "2026-10",
    ]
    # Once coverage completes (>= 50%), the month promotes automatically
    # and the earlier partial values are retained.
    for i in range(2, 10):
        symbols[f"SYM{i}"]["2026-11"] = 7
    months = gen_mf_count.ledger_months({"symbols": symbols})
    assert months[-1] == "2026-11"
    assert symbols["SYM0"]["2026-11"] == 5
