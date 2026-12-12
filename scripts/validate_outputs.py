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

    python scripts/validate_outputs.py [--target circuits|ownership|mf|all]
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
}

MIN_SYMBOLS: Dict[str, int] = {
    "circuits": 3_000,
    "ownership": 1_000,
    "mf": 1_000,
}

_LITERAL_RE = re.compile(r'"((?:\\.|[^"\\])*)"')
_CONST_DECL_RE = re.compile(r"(?m)^\s*const\s+\w+\s*=")
_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9\-&]*$")


def longest_literal(text: str) -> int:
    """Length of the longest double-quoted string literal *content*."""
    return max((len(match.group(1)) for match in _LITERAL_RE.finditer(text)), default=0)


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


def count_symbols(target: str, text: str) -> int:
    """Count distinct embedded symbols for one indicator from its data blocks."""
    symbols = set()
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
    if row["symbols"] < MIN_SYMBOLS[target]:  # type: ignore[operator]
        errors.append(
            f"only {row['symbols']} symbols (< {MIN_SYMBOLS[target]} floor)"
        )
    row["ok"] = not errors
    return row


def select_targets(target: str) -> List[str]:
    if target == "all":
        return ["circuits", "ownership", "mf"]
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
        choices=["circuits", "ownership", "mf", "all"],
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
