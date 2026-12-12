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
# CE10117 token budget: TradingView compiles ~1 token per literal char, so
# the combined bundle's total embedded literal chars stay well under the
# 100,256-token ceiling even after MF history grows to 10 months.
COMBINED_MAX_LITERAL_CHARS = 90_000

# CE10295 (main body too long) prevention for the combined bundle: the
# global scope may only hold indicator/inputs/constants/var tables and a
# tiny barstate.islast trigger; all data and rendering live in functions.
MAX_MAIN_BODY_STATEMENTS = 80
GLOBAL_LARGE_LITERAL_CHARS = 200
MAX_LARGE_LITERALS_PER_FUNCTION = 10

_LITERAL_RE = re.compile(r'"((?:\\.|[^"\\])*)"')
_CONST_DECL_RE = re.compile(r"(?m)^\s*const\s+\w+\s*=")
_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9\-&]*$")
_INPUT_CALL_RE = re.compile(r"input\.(?:int|float)\s*\(")
_CONTINUATION_RE = re.compile(r"(?:\+|\band\b|\bor\b|\?|:)\s*$")


def total_literal_chars(text: str) -> int:
    """Sum of all double-quoted literal lengths (CE10117 token proxy)."""
    return sum(len(literal) for literal in _LITERAL_RE.findall(text))


def _unified_records(text: str) -> List[List[str]]:
    """Decoded unified records (field lists) from f_uni_part* literals."""
    records: List[List[str]] = []
    for literal in function_literals(text, "f_uni_part"):
        for record in literal.split(";"):
            if record:
                fields = record.split("|")
                if _SYMBOL_RE.match(fields[0]):
                    records.append(fields)
    return records


def _unified_counts(text: str) -> Dict[str, int]:
    counts = {"circuits": 0, "mf": 0, "ownership": 0}
    for fields in _unified_records(text):
        band = fields[1] if len(fields) > 1 else ""
        if band != "X":
            counts["circuits"] += 1
        if len(fields) > 2 and fields[2] != "":
            counts["mf"] += 1
        if len(fields) > 3 and fields[3] != "":
            counts["ownership"] += 1
    return counts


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


_FUNC_HEADER_RE = re.compile(r"^([A-Za-z_]\w*)\s*\(.*\)\s*=>\s*$")
_INLINE_RE = re.compile(r'inline\s*=\s*"([^"]*)"')


def _split_top_level_args(source: str) -> List[str]:
    """Split a call-argument string on top-level commas (quote/paren aware)."""
    args: List[str] = []
    current: List[str] = []
    depth = 0
    in_string = False
    escaped = False
    for char in source:
        if in_string:
            current.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
            current.append(char)
        elif char in "([{":
            depth += 1
            current.append(char)
        elif char in ")]}":
            depth -= 1
            current.append(char)
        elif char == "," and depth == 0:
            args.append("".join(current))
            current = []
        else:
            current.append(char)
    if current:
        args.append("".join(current))
    return args


def _input_title(line: str) -> str:
    """The title (2nd positional argument) of an ``input.*(...)`` call."""
    match = re.search(r"input\.\w+\((.*)\)\s*$", line.strip())
    if not match:
        return ""
    args = _split_top_level_args(match.group(1))
    if len(args) < 2:
        return ""
    title = args[1].strip()
    if len(title) >= 2 and title[0] == '"' and title[-1] == '"':
        return title[1:-1]
    return title


def find_inline_title_violations(text: str) -> List[int]:
    """Lines where a 2nd+ ``input.*`` sharing an ``inline=`` key carries a
    non-empty title (Pine CW10026: only the first input in an inline group
    may have a combined title; the rest must use ``""`` + ``tooltip=``)."""
    violations: List[int] = []
    seen: set = set()
    for lineno, line in enumerate(text.splitlines(), start=1):
        if "input." not in line:
            continue
        inline_match = _INLINE_RE.search(line)
        if not inline_match:
            continue
        key = inline_match.group(1)
        if key in seen and _input_title(line) != "":
            violations.append(lineno)
        seen.add(key)
    return violations


def _call_arg_lists(text: str, func_name: str) -> List[Tuple[int, List[str]]]:
    """``(lineno, args)`` for every ``func_name(...)`` call, quote/paren aware."""
    results: List[Tuple[int, List[str]]] = []
    for match in re.finditer(rf"{re.escape(func_name)}\s*\(", text):
        start = match.end()  # index just after '('
        depth = 1
        in_string = False
        escaped = False
        index = start
        while index < len(text) and depth > 0:
            char = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
            elif char == '"':
                in_string = True
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            index += 1
        inner = text[start : index - 1] if depth == 0 else text[start:]
        lineno = text.count("\n", 0, match.start()) + 1
        results.append((lineno, _split_top_level_args(inner)))
    return results


def find_str_pos_arity_violations(text: str) -> List[int]:
    """Lines whose ``str.pos(...)`` call does not have exactly 2 arguments
    (Pine v6 CE10115: str.pos takes only source + target)."""
    return [
        lineno
        for lineno, args in _call_arg_lists(text, "str.pos")
        if len(args) != 2
    ]


def find_bad_substring_calls(text: str) -> List[int]:
    """Lines with length-style ``str.substring`` misuse.

    Pine v6 ``str.substring(s, begin, end)`` takes an END index, so
    ``(x, pos, 2)`` with non-zero pos and ``(x, start, p2 - start)``
    (a length) both slice the wrong range."""
    bad: List[int] = []
    for lineno, args in _call_arg_lists(text, "str.substring"):
        if len(args) != 3:
            continue
        begin = args[1].strip()
        end = args[2].strip()
        # (computed_pos, small_literal) is length-style misuse; a numeric
        # begin like (pair, 1, 2) is a correct end-index single-char slice.
        if end.isdigit() and not begin.isdigit():
            bad.append(lineno)
        elif re.fullmatch(r"[A-Za-z_]\w* - [A-Za-z_]\w*", end):
            bad.append(lineno)
    return bad


def _iter_scopes(text: str):
    """Yield ``(kind, name, lineno, line)`` per non-blank, non-comment line.

    ``kind`` is ``"function"`` inside a user-defined function body (name set)
    or ``"global"`` in the main body.  A function starts at a 0-indent
    ``name(...) =>`` header and ends at the next 0-indent line."""
    in_function = None
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        header = _FUNC_HEADER_RE.match(line) if indent == 0 else None
        if header:
            in_function = header.group(1)
            yield ("function", in_function, lineno, line)
            continue
        if in_function is not None and indent == 0:
            in_function = None
        yield ("function" if in_function else "global", in_function, lineno, line)


def count_main_body_statements(text: str) -> int:
    """Top-level executable statements outside functions and ``input.*``
    declarations (the CE10295 main-body budget)."""
    count = 0
    for kind, name, _lineno, line in _iter_scopes(text):
        if kind != "global":
            continue
        if "input." in line:  # input declarations are exempt
            continue
        count += 1
    return count


def find_global_large_literals(text: str, threshold: int = GLOBAL_LARGE_LITERAL_CHARS) -> List[int]:
    """Line numbers of >threshold literals in global scope (data chunks
    must live inside lookup functions, not the main body)."""
    bad: List[int] = []
    for kind, _name, lineno, line in _iter_scopes(text):
        if kind != "global" or "input." in line:
            continue  # input declarations (titles/tooltips) are exempt
        if any(len(literal) > threshold for literal in _LITERAL_RE.findall(line)):
            bad.append(lineno)
    return bad


def find_overloaded_functions(
    text: str, threshold: int = GLOBAL_LARGE_LITERAL_CHARS
) -> List[str]:
    """Function names holding more than MAX_LARGE_LITERALS_PER_FUNCTION
    large literals (per-function bytecode limit risk)."""
    counts: Dict[str, int] = {}
    for kind, name, _lineno, line in _iter_scopes(text):
        if kind == "function" and name:
            counts[name] = counts.get(name, 0) + sum(
                1 for literal in _LITERAL_RE.findall(line) if len(literal) > threshold
            )
    return [
        name
        for name, total in counts.items()
        if total > MAX_LARGE_LITERALS_PER_FUNCTION
    ]


def function_literals(text: str, prefix: str) -> List[str]:
    """All string literals inside functions whose name starts with prefix."""
    literals: List[str] = []
    for kind, name, _lineno, line in _iter_scopes(text):
        if kind == "function" and name and name.startswith(prefix):
            literals.extend(_LITERAL_RE.findall(line))
    return literals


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
    literals = (
        function_literals(text, block)
        if block.startswith("f_")
        else _block_literals(text, block)
    )
    for literal in literals:
        for record in literal.split(";"):
            symbol = record.split(",")[0].strip()
            if symbol and _SYMBOL_RE.match(symbol):
                symbols.add(symbol)
    return len(symbols)


def count_symbols(target: str, text: str) -> int:
    """Count distinct embedded symbols for one indicator from its data blocks."""
    symbols = set()
    if target == "combined":
        return _unified_counts(text)["circuits"]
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
        "total_literal_chars": 0,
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
    row["total_literal_chars"] = total_literal_chars(text)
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
    if target == "combined" and row["total_literal_chars"] > COMBINED_MAX_LITERAL_CHARS:  # type: ignore[operator]
        errors.append(
            f"total literal chars {row['total_literal_chars']} > "
            f"{COMBINED_MAX_LITERAL_CHARS} (CE10117 token budget)"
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
    for lineno in find_inline_title_violations(text):
        errors.append(
            f"line {lineno}: non-empty title on 2nd+ inline input (CW10026)"
        )
    for lineno in find_str_pos_arity_violations(text):
        errors.append(f"line {lineno}: str.pos() must have exactly 2 arguments (CE10115)")
    if target == "combined":
        for lineno in find_bad_substring_calls(text):
            errors.append(
                f"line {lineno}: length-style str.substring() call "
                "(Pine uses end-index semantics)"
            )
    if row["symbols"] < MIN_SYMBOLS[target]:  # type: ignore[operator]
        errors.append(
            f"only {row['symbols']} symbols (< {MIN_SYMBOLS[target]} floor)"
        )
    if target == "combined":
        main_body = count_main_body_statements(text)
        row["main_body_statements"] = main_body
        if main_body > MAX_MAIN_BODY_STATEMENTS:
            errors.append(
                f"main body has {main_body} statements "
                f"(> {MAX_MAIN_BODY_STATEMENTS}, CE10295 risk)"
            )
        for lineno in find_global_large_literals(text):
            errors.append(
                f"line {lineno}: large data literal in global scope (CE10295)"
            )
        for func_name in find_overloaded_functions(text):
            errors.append(
                f"function {func_name} holds >{MAX_LARGE_LITERALS_PER_FUNCTION} "
                "large literals (CE10295 risk)"
            )
        unified = _unified_counts(text)
        mf_symbols = unified["mf"]
        own_symbols = unified["ownership"]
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
        "| File | Characters | Longest literal | Literal chars | const | Symbols | Min symbols | Status |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        status = "✅ PASS" if row["ok"] else "❌ FAIL: " + "; ".join(row["errors"])  # type: ignore[arg-type]
        lines.append(
            f"| {row['file']} | {row['chars']} | {row['longest_literal']} "
            f"| {row.get('total_literal_chars', 0)} | {row['const_count']} | {row['symbols']} | {row['min_symbols']} | {status} |"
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
