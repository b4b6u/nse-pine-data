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


def test_input_option_clash_is_rejected():
    """CE10120: input.int/float must not mix options= with minval/maxval/step."""
    bad = 'x = input.int(4, "M", minval=1, maxval=4, options=[4, 6])\n'
    assert validate_outputs.find_input_option_clashes(bad) == [1]
    bad_float = 'y = input.float(1.0, "F", step=0.5, options=[1.0, 2.0])\n'
    assert validate_outputs.find_input_option_clashes(bad_float) == [1]
    multi = 'x = input.int(4, "M",\n    minval=1, options=[4])\n'
    assert validate_outputs.find_input_option_clashes(multi) == [1]
    good = 'x = input.int(4, "M", options=[4, 6, 8, 10])\n'
    assert validate_outputs.find_input_option_clashes(good) == []
    ranged = 'x = input.int(4, "M", minval=1, maxval=9)\n'
    assert validate_outputs.find_input_option_clashes(ranged) == []


def test_bad_continuation_is_rejected():
    """CE10156: trailing operator + next line indented 0 or multiple of 4."""
    bad4 = 'var string S = "a" +\n    "b"\n'
    assert validate_outputs.find_bad_continuations(bad4) == [1]
    bad0 = 'var string S = "a" +\n"b"\n'
    assert validate_outputs.find_bad_continuations(bad0) == [1]
    bad_kw = 'x = a and\n    b\n'
    assert validate_outputs.find_bad_continuations(bad_kw) == [1]
    # Indentation that Pine accepts (not 0, not a multiple of 4).
    good = 'var string S = "a" +\n     "b"\n'
    assert validate_outputs.find_bad_continuations(good) == []
    # Array-element commas are the sanctioned multi-line form here.
    arr = 'var array<string> A = array.from(\n     "x",\n     "y")\n'
    assert validate_outputs.find_bad_continuations(arr) == []


def test_validate_file_rejects_ce10120_and_ce10156(tmp_path):
    text = _good_circuits_text().replace(
        'indicator("t", overlay=true)',
        'indicator("t", overlay=true)\n'
        'm = input.int(4, "M", minval=1, options=[4])\n'
        'var string S = "a" +\n    "b"',
    )
    path = tmp_path / "nse_circuit_limit.pine"
    path.write_text(text, encoding="utf-8")
    row = validate_outputs.validate_file(path, "circuits")
    assert not row["ok"]
    joined = " ".join(row["errors"])
    assert "CE10120" in joined and "CE10156" in joined


def test_generated_outputs_pass_new_v6_checks():
    output_dir = PROJECT_ROOT / "output"
    for target, filename in validate_outputs.TARGET_FILES.items():
        row = validate_outputs.validate_file(output_dir / filename, target)
        assert row["ok"], f"{filename} failed validation: {row['errors']}"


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


def test_inline_title_guard_catches_cw10026_violations():
    bad = (
        "//@version=6\n"
        'indicator("t", overlay=true)\n'
        'a = input.color(#111111, "Bands", inline="g")\n'
        'b = input.color(#222222, "5% band", inline="g")\n'
        'c = input.color(#333333, "", inline="g", tooltip="10% band")\n'
        'd = input.color(#444444, "Other", inline="h")\n'
    )
    assert validate_outputs.find_inline_title_violations(bad) == [4]


def test_main_body_guard_catches_global_data_bloat():
    fat = "X" * 300
    bad = (
        "//@version=6\n"
        'indicator("t", overlay=true)\n'
        f'GLOBAL_CHUNK = "{fat}"\n'
        "f_small(sym) =>\n"
        f'    str.contains("{fat}", sym)\n'
    )
    assert validate_outputs.find_global_large_literals(bad) == [3]
    assert validate_outputs.find_overloaded_functions(bad) == []

    overloaded = "//@version=6\nindicator(\"t\", overlay=true)\n"
    overloaded += "f_fat(sym) =>\n"
    for _ in range(11):
        overloaded += f'    str.contains("{fat}", sym)\n'
    assert validate_outputs.find_overloaded_functions(overloaded) == ["f_fat"]


def test_combined_file_has_tiny_main_body():
    path = PROJECT_ROOT / "output" / "nse_all_in_one.pine"
    text = path.read_text(encoding="utf-8")
    assert validate_outputs.count_main_body_statements(text) <= 80
    assert validate_outputs.find_global_large_literals(text) == []
    assert validate_outputs.find_overloaded_functions(text) == []
    assert validate_outputs.find_inline_title_violations(text) == []


def test_str_pos_arity_guard_catches_ce10115():
    bad = (
        "//@version=6\n"
        'indicator("t", overlay=true)\n'
        'x = str.pos(chunk, ";", start)\n'
        'y = str.pos(B62, str.substring(pair, 0, 1))\n'
    )
    assert validate_outputs.find_str_pos_arity_violations(bad) == [3]
    good = (
        "//@version=6\n"
        'indicator("t", overlay=true)\n'
        'y = str.pos(B62, str.substring(pair, 0, 1)) * 62 + str.pos(B62, str.substring(pair, 1, 2))\n'
        'z = str.pos(tail, ";")\n'
    )
    assert validate_outputs.find_str_pos_arity_violations(good) == []


def test_bad_substring_guard_catches_length_style_calls():
    bad = (
        "//@version=6\n"
        'indicator("t", overlay=true)\n'
        "a = f_b62(str.substring(payload, idx * 2, 2))\n"
        "b = str.substring(chunk, start, p2 - start)\n"
        "c = str.substring(pair, 1, 2)\n"
        "d = str.substring(tail, 0, p2)\n"
        "e = f_b62(str.substring(payload, idx * 2, idx * 2 + 2))\n"
        "f = str.substring(chunk, start)\n"
    )
    assert validate_outputs.find_bad_substring_calls(bad) == [3, 4]


def test_generated_outputs_have_clean_str_calls():
    output_dir = PROJECT_ROOT / "output"
    for target, filename in validate_outputs.TARGET_FILES.items():
        text = (output_dir / filename).read_text(encoding="utf-8")
        assert validate_outputs.find_str_pos_arity_violations(text) == [], filename
    combined = (output_dir / "nse_all_in_one.pine").read_text(encoding="utf-8")
    assert validate_outputs.find_bad_substring_calls(combined) == []
