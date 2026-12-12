#!/usr/bin/env python3
"""Zero-network validation gate for the generated Pine Script outputs.

Checks every selected ``output/*.pine`` file for the safety rules the local
generators and GitHub Actions both rely on:

* file exists, is non-empty and valid UTF-8
* total characters < 150,000
* starts with ``//@version=6``
* longest double-quoted string literal content <= 2,500 characters
* zero ``const`` Pine declarations
* symbol coverage at or above a per-indicator floor, so a broken scrape can
  never overwrite a previously good ``.pine`` file

Usage::

    python scripts/validate_outputs.py [--target circuits|ownership|mf|combined|all]
                                       [--output-dir DIR]
                                       [--markdown-summary]

Exit code is non-zero when any selected file fails a check, which makes the
script safe to use as a pre-commit gate in CI before any bot commit.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Dict, List, Sequence

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "output"

MAX_PINE_CHARS = 150_000
MAX_LITERAL_CHARS = 2_500

TARGET_FILES: Dict[str, str] = {
    "circuits": "nse_circuit_limit.pine",
    "ownership": "nse_fund_ownership.pine",
    "mf": "nse_mf_count.pine",
    "combined": "nse_all_in_one.pine",
}

# For "combined" the headline count is the embedded circuit universe; the
# MF-held and ownership floors are enforced separately in validate_file.
MIN_SYMBOLS: Dict[str, int] = {
    "circuits": 3_000,
    "ownership": 1_000,
    "mf": 1_000,
    "combined": 3_000,
}

COMBINED_MIN_MF_SYMBOLS = 1_000
COMBINED_MIN_OWNERSHIP_SYMBOLS = 1_000

_LITERAL_RE = re.compile(r'"((?:\\.|[^"\\])*)"')
_CONST_DECL_RE = re.compile(r"(?m)^\s*const\s+\w+\s*=")
_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9\-&]*$")
_INPUT_CALL_RE = re.compile(r"input\.(?:int|float)\s*\(")
_CONTINUATION_RE = re.compile(r"(?:\+|\band\b|\bor\b|\?|:)\s*$")


def longest_literal(text: str) -> int:
    """Length of the longest double-quoted string literal *content*."""
    return max((len(match.group(1)) for match in _LITERAL_RE.finditer(text)), default=0)


def find_input_option_clashes(text: str) -> List[int]:
    """Line numbers of ``input.int/float`` calls mixing ``options=`` with
    ``minval=``/``maxval=``/``step=`` (Pine v6 CE10120).

    Calls are accumulated across lines until their parentheses balance
    (quotes respected), so a call split over several lines is still caught.
    """
    clashes: List[int] = []
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        match = _INPUT_CALL_RE.search(lines[index])
        if not match:
            index += 1
            continue
        start = index
        call_lines = [lines[index][match.start():]]
        depth = 0
        in_str = False
        while index < len(lines):
            segment = call_lines[-1] if index == start else lines[index]
            if index != start:
                call_lines.append(lines[index])
            for char in segment:
                if char == '"':
                    in_str = not in_str
                elif not in_str and char == "(":
                    depth += 1
                elif not in_str and char == ")":
                    depth -= 1
            if depth <= 0:
                break
            index += 1
        call = "\n".join(call_lines)
        if "options=" in call and any(
            kw in call for kw in ("minval=", "maxval=", "step=")
        ):
            clashes.append(start + 1)
        index += 1
    return clashes


def find_bad_continuations(text: str) -> List[int]:
    """Line numbers ending in an operator whose next line is indented by 0
    or a multiple of 4 spaces (Pine v6 CE10156).

    Comment lines are exempt: a header comment ending in ':' is prose, not
    a Pine continuation."""
    bad: List[int] = []
    lines = text.splitlines()
    for index, line in enumerate(lines[:-1]):
        if line.lstrip().startswith("//"):
            continue
        if _CONTINUATION_RE.search(line):
            nxt = lines[index + 1]
            if nxt.lstrip().startswith("//"):
                continue
            indent = len(nxt) - len(nxt.lstrip(" "))
            if indent % 4 == 0:
                bad.append(index + 1)
    return bad


def count_const_declarations(text: str) -> int:
    """Number of ``const`` declarations (the word in a comment is harmless)."""
    return len(_CONST_DECL_RE.findall(text))


def _block_literals(text: str, name: str) -> List[str]:
    """String literals inside the ``array.from(...)`` block assigned to ``name``."""
    match = re.search(
        rf"{re.escape(name)}\s*=.*?array\.from\((.*?)\)\s*(?:\n|$)",
        text,
        flags=re.DOTALL,
    )
    if not match:
        return []
    return _LITERAL_RE.findall(match.group(1))


def _record_symbols(text: str, block: str) -> int:
    symbols = set()
    for literal in _block_literals(text, block):
        for record in literal.split(";"):
            symbol = record.split(",")[0].strip()
            if symbol and _SYMBOL_RE.match(symbol):
                symbols.add(symbol)
    return len(symbols)


def count_symbols(target: str, text: str) -> int:
    """Count distinct embedded symbols for one indicator from its data blocks."""
    symbols = set()
    if target == "combined":
        for name in ("CIR_B2", "CIR_B5", "CIR_B10", "CIR_B20", "CIR_BNB"):
            for literal in _block_literals(text, name):
                for token in literal.split(","):
                    token = token.strip()
                    if token and _SYMBOL_RE.match(token):
                        symbols.add(token)
        return len(symbols)
    if target == "circuits":
        for name in ("CH_B2", "CH_B5", "CH_B10", "CH_B20", "CH_BNB"):
            for literal in _block_literals(text, name):
                for token in literal.split(","):
                    token = token.strip()
                    if token and _SYMBOL_RE.match(token):
                        symbols.add(token)
    elif target == "ownership":
        for literal in _block_literals(text, "OW_CHUNKS"):
            for record in literal.split(";"):
                symbol = record.split(",")[0].strip()
                if symbol and _SYMBOL_RE.match(symbol):
                    symbols.add(symbol)
    elif target == "mf":
        for literal in _block_literals(text, "MF_CHUNKS"):
            for record in literal.split(";"):
                symbol = record.split(",")[0].strip()
                if symbol and _SYMBOL_RE.match(symbol):
                    symbols.add(symbol)
    else:  # pragma: no cover - guarded by argparse choices
        raise ValueError(f"unknown target: {target}")
    return len(symbols)


def validate_file(path: Path, target: str) -> Dict[str, object]:
    """Validate one ``.pine`` file; returns a metrics dict with ``ok``/``errors``."""
    row: Dict[str, object] = {
        "target": target,
        "file": path.name,
        "chars": 0,
        "longest_literal": 0,
        "const_count": 0,
        "symbols": 0,
        "min_symbols": MIN_SYMBOLS[target],
        "errors": [],
    }
    errors: List[str] = row["errors"]  # type: ignore[assignment]
    if not path.exists():
        errors.append("file missing")
        row["ok"] = False
        return row
    raw = path.read_bytes()
    if not raw:
        errors.append("file empty")
        row["ok"] = False
        return row
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        errors.append(f"not valid UTF-8 ({exc})")
        row["ok"] = False
        return row

    row["chars"] = len(text)
    row["longest_literal"] = longest_literal(text)
    row["const_count"] = count_const_declarations(text)
    row["symbols"] = count_symbols(target, text)

    if not text.startswith("//@version=6"):
        errors.append("missing //@version=6 header")
    if len(text) >= MAX_PINE_CHARS:
        errors.append(f"{len(text)} chars >= {MAX_PINE_CHARS}")
    if row["longest_literal"] > MAX_LITERAL_CHARS:  # type: ignore[operator]
        errors.append(
            f"longest literal {row['longest_literal']} > {MAX_LITERAL_CHARS}"
        )
    if row["const_count"]:  # type: ignore[arg-type]
        errors.append(f"{row['const_count']} const declaration(s)")
    for lineno in find_input_option_clashes(text):
        errors.append(
            f"line {lineno}: input.int/float mixes options= with "
            "minval=/maxval=/step= (CE10120)"
        )
    for lineno in find_bad_continuations(text):
        errors.append(
            f"line {lineno}: multi-line continuation followed by "
            "0/multiples-of-4 indentation (CE10156)"
        )
    if row["symbols"] < MIN_SYMBOLS[target]:  # type: ignore[operator]
        errors.append(
            f"only {row['symbols']} symbols (< {MIN_SYMBOLS[target]} floor)"
        )
    if target == "combined":
        mf_symbols = _record_symbols(text, "MF_CHUNKS")
        own_symbols = _record_symbols(text, "OW_CHUNKS")
        row["mf_symbols"] = mf_symbols
        row["own_symbols"] = own_symbols
        if mf_symbols < COMBINED_MIN_MF_SYMBOLS:
            errors.append(
                f"only {mf_symbols} MF symbols (< {COMBINED_MIN_MF_SYMBOLS} floor)"
            )
        if own_symbols < COMBINED_MIN_OWNERSHIP_SYMBOLS:
            errors.append(
                f"only {own_symbols} ownership symbols "
                f"(< {COMBINED_MIN_OWNERSHIP_SYMBOLS} floor)"
            )
        for var_name, default_pos in (
            ("cirPos", "Top Right"),
            ("mfPos", "Bottom Right"),
            ("ownPos", "Bottom Left"),
        ):
            if not re.search(
                rf'{var_name} = input\.string\("{default_pos}"', text
            ):
                errors.append(f'{var_name} Separate-mode default "{default_pos}" missing')
        if not re.search(r'mfVert\d = stacked\d or mfLayoutMode == "Vertical"', text):
            errors.append("stacked/unified MF forced-Vertical logic missing")
        if 'displayMode = input.string("Separate Tables"' not in text:
            errors.append('displayMode default "Separate Tables" missing')
    row["ok"] = not errors
    return row


def select_targets(target: str) -> List[str]:
    if target == "all":
        return ["circuits", "ownership", "mf", "combined"]
    return [target]


def render_markdown(rows: Sequence[Dict[str, object]]) -> str:
    lines = [
        "| File | Characters | Longest literal | const | Symbols | Min symbols | Status |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        status = "✅ PASS" if row["ok"] else "❌ FAIL: " + "; ".join(row["errors"])  # type: ignore[arg-type]
        lines.append(
            f"| {row['file']} | {row['chars']} | {row['longest_literal']} "
            f"| {row['const_count']} | {row['symbols']} | {row['min_symbols']} | {status} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate generated .pine outputs (zero network)"
    )
    parser.add_argument(
        "--target",
        choices=["circuits", "ownership", "mf", "combined", "all"],
        default="all",
        help="which indicator(s) to validate (default: all)",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="directory containing the .pine files",
    )
    parser.add_argument(
        "--markdown-summary",
        action="store_true",
        help="print a Markdown table suitable for $GITHUB_STEP_SUMMARY",
    )
    args = parser.parse_args(argv)

    output_dir = Path(args.output_dir)
    rows = [
        validate_file(output_dir / TARGET_FILES[target], target)
        for target in select_targets(args.target)
    ]

    if args.markdown_summary:
        print(render_markdown(rows), end="")
    else:
        for row in rows:
            status = "PASS" if row["ok"] else "FAIL"
            print(
                f"[{status}] {row['file']}: chars={row['chars']} "
                f"longest_literal={row['longest_literal']} "
                f"const={row['const_count']} symbols={row['symbols']} "
                f"(min {row['min_symbols']})"
            )
            for error in row["errors"]:  # type: ignore[union-attr]
                print(f"  - {error}", file=sys.stderr)

    return 0 if all(row["ok"] for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
