"""Unit tests for scripts/validate_outputs.py (the shared CI/local gate)."""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import validate_outputs  # noqa: E402


def _good_circuits_text(symbols: int = 3100) -> str:
    # Pack into <=2,500-char literals on symbol boundaries, like a real file.
    parts, current = [], ""
    for i in range(symbols):
        token = f"SYM{i:05d}"
        candidate = f"{token}," if not current else f"{current}{token},"
        if len(candidate) > 2400:
            parts.append(current)
            current = f"{token},"
        else:
            current = candidate
    if current:
        parts.append(current)
    literals = ",\n".join(f'     "{part}"' for part in parts)
    return (
        "//@version=6\n"
        'indicator("t", overlay=true)\n'
        "var array<string> CH_B2 = array.from(\n"
        f"{literals})\n"
    )


def test_validate_file_passes_a_good_pine(tmp_path):
    path = tmp_path / "nse_circuit_limit.pine"
    path.write_text(_good_circuits_text(), encoding="utf-8")

    row = validate_outputs.validate_file(path, "circuits")

    assert row["ok"] and row["errors"] == []
    assert row["symbols"] == 3100
    assert row["chars"] < validate_outputs.MAX_PINE_CHARS
    assert row["longest_literal"] <= validate_outputs.MAX_LITERAL_CHARS
    assert row["const_count"] == 0


def test_validate_file_rejects_each_gate_violation(tmp_path):
    cases = {
        "bad_header": _good_circuits_text().replace("//@version=6", "//@version=5", 1),
        "const_decl": _good_circuits_text() + "\nconst x = 1\n",
        "long_literal": (
            "//@version=6\n"
            'var array<string> CH_B2 = array.from(\n     "'
            + "A" * 2501
            + '")\n'
        ),
        "too_few_symbols": _good_circuits_text(symbols=10),
    }
    for name, text in cases.items():
        path = tmp_path / f"{name}.pine"
        path.write_text(text, encoding="utf-8")
        row = validate_outputs.validate_file(path, "circuits")
        assert not row["ok"], f"{name} should fail validation"
        assert row["errors"], f"{name} should explain the failure"


def test_validate_file_missing_and_empty(tmp_path):
    missing = validate_outputs.validate_file(tmp_path / "nope.pine", "mf")
    assert not missing["ok"] and "missing" in missing["errors"][0]

    empty = tmp_path / "nse_mf_count.pine"
    empty.write_text("", encoding="utf-8")
    row = validate_outputs.validate_file(empty, "mf")
    assert not row["ok"] and "empty" in row["errors"][0]


def test_count_symbols_marks_held_records_only(tmp_path):
    text = (
        "//@version=6\n"
        "var array<string> MF_CHUNKS = array.from(\n"
        '     "RELIANCE,658,665;TCS,460,466;")\n'
        'var string SEC_SYMBOLS = "," + "ZZZ;" + ","\n'
    )
    assert validate_outputs.count_symbols("mf", text) == 2


def test_main_exit_codes_and_markdown(tmp_path, capsys):
    (tmp_path / "nse_circuit_limit.pine").write_text(
        _good_circuits_text(), encoding="utf-8"
    )
    assert (
        validate_outputs.main(
            ["--target", "circuits", "--output-dir", str(tmp_path)]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        validate_outputs.main(
            [
                "--target",
                "circuits",
                "--output-dir",
                str(tmp_path),
                "--markdown-summary",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "| nse_circuit_limit.pine |" in out and "PASS" in out

    assert (
        validate_outputs.main(
            ["--target", "mf", "--output-dir", str(tmp_path)]
        )
        == 1
    )
