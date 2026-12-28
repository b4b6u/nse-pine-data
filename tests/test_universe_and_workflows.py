#!/usr/bin/env python3
"""Zero-network tests for full-universe discovery, no 1,800 cap, IPO/OBV union,
ledger preservation, retry merge, and GitHub workflow guards."""

from __future__ import annotations

import inspect
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import gen_circuits  # noqa: E402
import gen_combined  # noqa: E402
import gen_mf_count  # noqa: E402
import gen_ownership  # noqa: E402
import symbol_universe  # noqa: E402
import update_mf_scheme_flows as mf_flows  # noqa: E402

WORKFLOW_DIR = ROOT / ".github" / "workflows"


def _sec_list_csv(symbols: list[str]) -> str:
    lines = ["Symbol,Series,Security Name,Band,Remarks"]
    for symbol in symbols:
        lines.append(f"{symbol},EQ,{symbol} LIMITED,20,\"-\"")
    return "\n".join(lines) + "\n"


def _minimal_flow_detail() -> dict:
    return {
        "month_name_1": "Nov-26",
        "month_name_2": "Oct-26",
        "month_name_3": "Sep-26",
        "month_name_4": "Aug-26",
        "stock_data": [
            {
                "schemecode": 1,
                "s_name1": "HDFC Flexi Cap Fund-Reg(G)",
                "fund_house": "HDFC Mutual Fund",
                "percent_aum": 1.5,
                "month_name_1": 10,
                "month_name_2": 10,
                "month_name_3": 10,
                "month_name_4": 10,
            }
        ],
    }


# --------------------------------------------------------------------------- #
# Universe discovery / no 1,800 cap / IPO + OBV union
# --------------------------------------------------------------------------- #


def test_symbol_universe_unions_master_ipos_historical_and_obv(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "mf_history.json").write_text(
        json.dumps(
            {
                "symbols": {"OLDHIST": {"2026-11": 5}},
                "unheld": ["OLDUNHELD"],
                "sec_symbols": ["OLDHIST", "OLDUNHELD"],
            }
        ),
        encoding="utf-8",
    )
    (data_dir / "shp_cache.json").write_text(
        json.dumps({"OLDSHP": {"p": 50.0, "q": "30-Sep-2026"}}),
        encoding="utf-8",
    )
    (data_dir / "circuits_cache.json").write_text(
        json.dumps({"symbols": {"OLDCIRC": "5%"}}),
        encoding="utf-8",
    )

    master_symbols = [f"NEWNSE{i:04d}" for i in range(1900)] + ["FRESHIPO"]
    master = {
        "symbols": master_symbols,
        "recent_ipos": ["FRESHIPO"],
        "errors": {},
    }
    universe = symbol_universe.discover_universe(
        master=master,
        project_root=tmp_path,
        obv_symbols=["OBVONE"],
    )

    assert universe["counts"]["nse_master"] == len(master_symbols) > 1800
    assert universe["counts"]["union"] > 1800
    for symbol in ("FRESHIPO", "OLDHIST", "OLDUNHELD", "OLDSHP", "OLDCIRC", "OBVONE"):
        assert symbol in universe["symbols"]
    assert universe["recent_ipos"] == ["FRESHIPO"]
    assert universe["obv_symbols"] == ["OBVONE"]
    assert "OLDSHP" in universe["existing"]["shp"]


def test_parse_equity_list_detects_recent_ipos_and_ignores_bad_rows():
    from datetime import date, timedelta

    recent = (date.today() - timedelta(days=20)).strftime("%d-%b-%Y")
    old = (date.today() - timedelta(days=900)).strftime("%d-%b-%Y")
    text = (
        "SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE\n"
        f"NEWIPO,New IPO Limited,EQ,{recent},10\n"
        f"OLDCO,Old Company Limited,EQ,{old},10\n"
        "bad symbol,Bad Row,EQ,01-JAN-2020,10\n"
    )
    listings = symbol_universe.parse_equity_list(text)
    assert set(listings) == {"NEWIPO", "OLDCO"}
    assert symbol_universe.recent_ipos(listings) == ["NEWIPO"]


def test_discover_obv_symbols_reads_local_files(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "obv_symbols.json").write_text(
        json.dumps({"symbols": ["OBVJSON", "RELIANCE"]}), encoding="utf-8"
    )
    (data_dir / "obv_symbols.txt").write_text("OBVTXT, TCS\n# comment\n", encoding="utf-8")
    empty_saras = tmp_path / "missing_saras"
    found = symbol_universe.discover_obv_symbols(
        project_root=tmp_path,
        sarasdesk_root=empty_saras,
    )
    assert found == ["OBVJSON", "OBVTXT", "RELIANCE", "TCS"]


def test_save_universe_manifest_is_atomic(tmp_path):
    universe = {
        "generated_ist": "28-Dec-2026 13:00 IST",
        "counts": {"union": 2},
        "recent_ipos": ["NEWIPO"],
        "obv_symbols": ["OBVONE"],
        "new_symbols": ["NEWIPO"],
        "nse_master": ["RELIANCE", "NEWIPO"],
        "symbols": ["OBVONE", "RELIANCE", "NEWIPO"],
        "errors": {},
    }
    target = symbol_universe.save_universe_manifest(universe, tmp_path / "universe.json")
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["recent_ipos"] == ["NEWIPO"]
    assert payload["obv_symbols"] == ["OBVONE"]
    assert not list(tmp_path.glob("*.tmp"))


# --------------------------------------------------------------------------- #
# MF: default limit None, no global cap, flows no cap
# --------------------------------------------------------------------------- #


def test_gen_mf_count_limit_defaults_to_none_and_resolves_more_than_1800(monkeypatch):
    assert inspect.signature(gen_mf_count.resolve_symbols).parameters["limit"].default is None
    entries = {f"SYM{i:04d}": i + 1 for i in range(1900)}
    seen: list[str] = []

    def fake_detail(symbol, fincode, **kwargs):
        seen.append(symbol)
        return None

    monkeypatch.setattr(gen_mf_count, "fetch_detail", fake_detail)
    monkeypatch.setattr(gen_mf_count.time, "sleep", lambda *a, **k: None)
    ledger = {
        "symbols": {},
        "unheld": [],
        "sec_symbols": [],
        "obv_symbols": [],
        "ipo_symbols": [],
        "discovery": {},
    }
    stats, _ = gen_mf_count.resolve_symbols(
        entries,
        ledger,
        workers=1,
        max_passes=1,
        history_path=None,
        retry_queue_path=None,
    )
    assert stats["offered"] == 1900
    assert len(seen) == 1900

    seen.clear()
    ledger2 = {
        "symbols": {},
        "unheld": [],
        "sec_symbols": [],
        "obv_symbols": [],
        "ipo_symbols": [],
        "discovery": {},
    }
    stats2, _ = gen_mf_count.resolve_symbols(
        entries,
        ledger2,
        workers=1,
        max_passes=1,
        limit=25,
        history_path=None,
        retry_queue_path=None,
    )
    assert stats2["offered"] == 25 and len(seen) == 25


def test_update_mf_scheme_flows_has_no_1800_cap(tmp_path, monkeypatch):
    entries = {f"SYM{i:04d}": i + 1 for i in range(1900)}
    monkeypatch.setattr(mf_flows, "fetch_stock_list", lambda *a, **k: entries)
    monkeypatch.setattr(mf_flows, "fetch_detail", lambda *a, **k: _minimal_flow_detail())
    monkeypatch.setattr(mf_flows.time, "sleep", lambda *a, **k: None)
    monkeypatch.setattr(mf_flows, "FLUSH_EVERY", 100000)
    out = tmp_path / "mf_scheme_flows.json"

    exit_code = mf_flows.main(["--out", str(out), "--workers", "1", "--min-symbols", "1"])

    assert exit_code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["symbol_count"] == 1900
    assert payload["month"] == "2026-11"


def test_flows_limit_defaults_to_none():
    # The CLI parser is inside main; default None is asserted via the argparse
    # contract documented in the script's --help path without network calls.
    source = (ROOT / "scripts" / "update_mf_scheme_flows.py").read_text(encoding="utf-8")
    assert '"--limit", type=int, default=None' in source


# --------------------------------------------------------------------------- #
# Ownership expansion + circuit merge
# --------------------------------------------------------------------------- #


def test_ownership_universe_placeholders_preserve_existing_and_skip_in_combined(tmp_path):
    cache = {
        "RELIANCE": {
            "u": "https://example.test/reliance.xml",
            "q": "30-Sep-2026",
            "p": 50.0,
            "f": 10.0,
            "d": 15.0,
            "b": 50.0,
        }
    }
    entries = {"RELIANCE": {"symbol": "RELIANCE"}}
    master = {
        "symbols": ["RELIANCE", "NEWIPO"],
        "recent_ipos": ["NEWIPO"],
        "errors": {},
    }
    gen_ownership.apply_universe_placeholders(
        cache,
        entries=entries,
        out_path=tmp_path / "out.pine",
        project_root=tmp_path,
        master=master,
    )
    assert "RELIANCE" in cache and cache["RELIANCE"]["p"] == 50.0
    assert "NEWIPO" in cache and cache["NEWIPO"]["p"] is None
    assert cache["NEWIPO"]["status"] == "pending"

    rows, _quarter = gen_combined.ownership_rows(cache)
    assert [row[0] for row in rows] == ["RELIANCE"]

    cache_path = tmp_path / "shp_cache.json"
    gen_ownership.save_cache(cache_path, cache)
    stored = json.loads(cache_path.read_text(encoding="utf-8"))
    assert stored["NEWIPO"]["p"] is None
    assert not list(tmp_path.glob("*.tmp"))


def test_circuits_merge_keeps_history_and_adds_ipo_and_obv():
    parsed = gen_circuits.parse_sec_list(_sec_list_csv(["RELIANCE", "TCS"]))
    nse = [f"NEWNSE{i:04d}" for i in range(1900)] + ["FRESHIPO"]
    merged = gen_circuits.merge_bands_with_universe(
        parsed,
        previous_symbols={"OLDHIST": "5%", "RELIANCE": "20%"},
        extra_symbols=nse,
        obv_symbols=["OBVONE"],
    )
    flat = {symbol: band for band, members in merged.items() for symbol in members}
    assert flat["RELIANCE"] == "20"
    assert flat["OLDHIST"] == "5"
    assert flat["FRESHIPO"] == "No Band"
    assert flat["OBVONE"] == "No Band"
    assert len(flat) > 1800


# --------------------------------------------------------------------------- #
# Ledger preservation + retry/checkpoint merge
# --------------------------------------------------------------------------- #


def test_mf_ledger_preserves_discovery_history_and_historical_tickers(tmp_path):
    history = tmp_path / "mf_history.json"
    ledger = gen_mf_count.load_history(history)
    gen_mf_count.merge_months(ledger, "OLDHIST", {"2026-10": 5, "2026-11": 6})
    ledger["obv_symbols"] = ["OBVONE"]
    ledger["ipo_symbols"] = ["FRESHIPO"]
    ledger["discovery"] = {"counts": {"union": 2001}, "master_ok": True}
    gen_mf_count.save_history(history, ledger)

    loaded = gen_mf_count.load_history(history)
    assert loaded["symbols"]["OLDHIST"] == {"2026-10": 5, "2026-11": 6}
    assert loaded["obv_symbols"] == ["OBVONE"]
    assert loaded["ipo_symbols"] == ["FRESHIPO"]
    assert loaded["discovery"]["counts"]["union"] == 2001


def test_retry_queue_roundtrip_targets_only_failed_symbols(tmp_path, monkeypatch):
    queue = tmp_path / "failed_symbols.json"
    gen_mf_count.save_retry_queue(queue, {"BBB": "HTTP 502", "CCC": "timeout"}, 3)
    assert gen_mf_count.load_retry_queue(queue) == ["BBB", "CCC"]

    entries = {"AAA": 1, "BBB": 2, "CCC": 3}
    seen: list[str] = []

    def fake_detail(symbol, fincode, **kwargs):
        seen.append(symbol)
        return None

    monkeypatch.setattr(gen_mf_count, "fetch_detail", fake_detail)
    monkeypatch.setattr(gen_mf_count.time, "sleep", lambda *a, **k: None)
    ledger = {
        "symbols": {},
        "unheld": [],
        "sec_symbols": [],
        "obv_symbols": [],
        "ipo_symbols": [],
        "discovery": {},
    }
    gen_mf_count.resolve_symbols(
        entries,
        ledger,
        retry_failed=True,
        retry_queue_path=queue,
        workers=1,
        max_passes=1,
        history_path=None,
    )
    assert set(seen) == {"BBB", "CCC"}
    assert not queue.exists()


# --------------------------------------------------------------------------- #
# Workflow sanity
# --------------------------------------------------------------------------- #


def test_workflows_have_dispatch_permissions_concurrency_timeout_and_gates():
    files = sorted(WORKFLOW_DIR.glob("*.yml"))
    assert files, "no workflow files found"
    groups: set[str] = set()
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert "workflow_dispatch:" in text, f"{path.name}: missing workflow_dispatch"
        assert re.search(r"(?m)^permissions:\n  contents: write\s*$", text), (
            f"{path.name}: missing explicit contents: write"
        )
        match = re.search(
            r"(?m)^concurrency:\n  group: (\S+)\n  cancel-in-progress: false\s*$",
            text,
        )
        assert match, f"{path.name}: missing per-workflow concurrency guard"
        groups.add(match.group(1))
        assert re.search(r"(?m)^    timeout-minutes: \d+\s*$", text), (
            f"{path.name}: missing timeout-minutes"
        )
        if path.name != "ci.yml":
            for token in ("force_refresh", "limit", "target"):
                assert token in text, f"{path.name}: missing input {token}"
            assert "scripts/gen_combined.py" in text, f"{path.name}: missing gen_combined"
            assert "validate_outputs.py --target all" in text, (
                f"{path.name}: missing --target all gate"
            )
            assert "git fetch origin main" in text, f"{path.name}: missing origin fetch"
            assert "--rebase" in text and "git push origin" in text, (
                f"{path.name}: missing rebase/push retry"
            )
    assert len(groups) == len(files), "workflow concurrency groups must be unique"
