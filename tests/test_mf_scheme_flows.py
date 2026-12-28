#!/usr/bin/env python3
"""Zero-network unit tests for scripts/update_mf_scheme_flows.py."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import update_mf_scheme_flows as mf  # noqa: E402


def _sample_detail() -> dict:
    return {
        "month_name_1": "Nov-26",
        "month_name_2": "Oct-26",
        "month_name_3": "Sep-26",
        "month_name_4": "Aug-26",
        "stock_data": [
            {
                "schemecode": 1,
                "s_name1": "HDFC Mid Cap Opportunities Fund-Reg(G)",
                "fund_house": "HDFC Mutual Fund",
                "percent_aum": 4.25,
                "month_name_1": 180,
                "month_name_2": 150,
                "month_name_3": 120,
                "month_name_4": 100,
            },
            {
                "schemecode": 2,
                "s_name1": "Parag Parikh Flexi Cap Fund-Reg(G)",
                "fund_house": "PPFAS Mutual Fund",
                "percent_aum": 6.10,
                "month_name_1": 50,
                "month_name_2": 0,
                "month_name_3": None,
                "month_name_4": None,
            },
            {
                "schemecode": 3,
                "s_name1": "SBI Small Cap Fund-Reg(G)",
                "fund_house": "SBI Mutual Fund",
                "percent_aum": 3.05,
                "month_name_1": 160,
                "month_name_2": 180,
                "month_name_3": 200,
                "month_name_4": 200,
            },
            {
                "schemecode": 4,
                "s_name1": "Axis Bluechip Fund-Reg(G)",
                "fund_house": "Axis Mutual Fund",
                "percent_aum": None,
                "month_name_1": None,
                "month_name_2": 90,
                "month_name_3": 100,
                "month_name_4": 100,
            },
            {
                "schemecode": 5,
                "s_name1": "Kotak Flexicap Fund-Reg(G)",
                "fund_house": "Kotak Mutual Fund",
                "percent_aum": 2.15,
                "month_name_1": 50,
                "month_name_2": 50,
                "month_name_3": 50,
                "month_name_4": 50,
            },
            {
                "schemecode": 99,
                "s_name1": "ICICI Pru Nifty 50 ETF",
                "fund_house": "ICICI Prudential Mutual Fund",
                "percent_aum": 31.50,
                "month_name_1": 900,
                "month_name_2": 800,
                "month_name_3": 700,
                "month_name_4": 600,
            },
            {
                "schemecode": 100,
                "s_name1": "Nippon India Nifty Midcap 150 Index Fund-Reg(G)",
                "fund_house": "Nippon India Mutual Fund",
                "percent_aum": 12.00,
                "month_name_1": 400,
                "month_name_2": 400,
                "month_name_3": 390,
                "month_name_4": 380,
            },
        ],
    }


def test_is_passive_scheme_classifies_etfs_and_index_funds() -> None:
    assert mf.is_passive_scheme("ICICI Pru Nifty Oil & Gas ETF") is True
    assert mf.is_passive_scheme("Nippon India ETF Nifty Infrastructure BeES") is True
    assert mf.is_passive_scheme("Tata BSE Select Business Groups Index Fund-Reg(G)") is True
    assert mf.is_passive_scheme("Motilal Oswal Nifty 500 FoF") is True
    assert mf.is_passive_scheme("HDFC Mid Cap Opportunities Fund-Reg(G)") is False
    assert mf.is_passive_scheme("Parag Parikh Flexi Cap Fund-Reg(G)") is False


def test_extract_scheme_flows_active_passive_and_gross_math() -> None:
    res = mf.extract_scheme_flows(_sample_detail())
    assert res is not None
    assert res["month"] == "2026-11"
    assert res["prev_month"] == "2026-10"
    entry = res["entry"]

    assert entry["active_holders"] == 4
    assert entry["passive_holders"] == 2
    assert entry["total_holders"] == 6
    assert entry["bought"] == 2
    assert entry["new_entries"] == 1
    assert entry["sold"] == 2
    assert entry["sold_out"] == 1
    assert entry["net_buyers"] == 0
    assert [h["month"] for h in entry["history_3m"]] == ["2026-09", "2026-10", "2026-11"]
    assert entry["history_3m"][-1] == {"month": "2026-11", "net_buyers": 0, "bought": 2, "sold": 2}

    top = entry["top_5_funds"]
    assert [f["scheme_name"] for f in top] == [
        "Parag Parikh Flexi Cap Fund-Reg(G)",
        "HDFC Mid Cap Opportunities Fund-Reg(G)",
        "SBI Small Cap Fund-Reg(G)",
        "Kotak Flexicap Fund-Reg(G)",
    ]
    assert all(f["is_passive"] is False for f in top)
    assert [f["action"] for f in top] == ["new", "added", "cut", "held"]


def test_merge_history_3m_preserves_prior_months_and_caps_at_3() -> None:
    existing = [
        {"month": "2026-08", "net_buyers": 5, "bought": 10, "sold": 5},
        {"month": "2026-09", "net_buyers": 8, "bought": 12, "sold": 4},
    ]
    incoming = [
        {"month": "2026-10", "net_buyers": 11, "bought": 15, "sold": 4},
        {"month": "2026-11", "net_buyers": 14, "bought": 20, "sold": 6},
    ]
    merged = mf.merge_history_3m(existing, incoming)
    assert [m["month"] for m in merged] == ["2026-09", "2026-10", "2026-11"]
    assert merged[-1]["net_buyers"] == 14


def test_validate_scheme_flows_rejects_bad_threshold_and_invariants() -> None:
    ledger = {"symbols": {}}
    res = mf.extract_scheme_flows(_sample_detail())
    assert res is not None
    mf.merge_symbol_flow(ledger, "RELIANCE", res)
    payload = mf.finalize_payload(ledger, updated_ist="28-Dec-2026 10:30 IST")

    assert mf.validate_scheme_flows(payload, min_symbols=1) == []
    assert any("only 1 symbols" in e for e in mf.validate_scheme_flows(payload, min_symbols=200))
    bad = dict(payload)
    bad["symbols"] = {"RELIANCE": {**payload["symbols"]["RELIANCE"], "net_buyers": 999}}
    assert any("net_buyers" in e for e in mf.validate_scheme_flows(bad, min_symbols=1))
