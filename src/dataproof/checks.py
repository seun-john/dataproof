"""Recalculate reported numbers from the data behind them.

DataProof recomputes; it does not decide whether a number is the right thing to report.
Every result keeps the inputs and the recomputed value so rounding and lineage can be
inspected.
"""

from __future__ import annotations

import csv
import functools
import io
import math
import re
import statistics
from collections.abc import Callable
from decimal import ROUND_HALF_UP, Decimal
from itertools import pairwise
from pathlib import Path
from typing import Any

from .core import InputError, coverage, finding, inside, number, report, require

MAX_CSV_BYTES = 20 * 1024 * 1024
DEFAULT_TOLERANCE = 0.05


def _iqr(values: list[float]) -> float:
    """Interquartile range with SPSS Explore's weighted-average quartiles ((n + 1)p)."""
    q1, _, q3 = statistics.quantiles(values, n=4, method="exclusive")
    return q3 - q1


AGGREGATES: dict[str, Callable[[list[float]], float]] = {
    "sum": sum,
    "mean": statistics.fmean,
    "median": statistics.median,
    "count": lambda v: float(len(v)),
    "min": min,
    "max": max,
    # Sample standard deviation (n - 1), as SPSS and Excel's STDEV.S report it.
    "sd": statistics.stdev,
    "iqr": _iqr,
}
# Statistics that need at least two values.
NEEDS_TWO = ("sd", "iqr")

CHI2_STATS = ("chi2", "p", "df", "cramers_v")
CSV_OPS = (*AGGREGATES, "share", "pearson", "slope", "welch_t", "welch_p")
PATTERNS = ("rising", "falling", "peak", "trough")


def _values(check: dict[str, Any], key: str = "values") -> list[float]:
    raw = require(check, key, list)
    if not raw:
        raise InputError(f"'{key}' must not be empty")
    return [number(v) for v in raw]


def reported_number(value: Any) -> float:
    """A reported value as typed in a report: 52.4, "52.4" or "52.4%"."""
    if isinstance(value, str):
        value = value.strip().removesuffix("%").strip()
    return number(value)


class DataError(InputError):
    """The data a check points at cannot be used. Reported on that check only."""


FILTER_OPS = ("equals", "not_equals", "in", "gt", "gte", "lt", "lte")


def _conditions(check: dict[str, Any]) -> list[dict[str, Any]]:
    """`filter` is one condition or a list of them, all of which must hold for a row."""
    raw = check.get("filter")
    if raw is None:
        return []
    conditions = raw if isinstance(raw, list) else [raw]
    for cond in conditions:
        if not isinstance(cond, dict) or not isinstance(cond.get("column"), str):
            raise InputError("each filter needs a 'column' and one of: " + ", ".join(FILTER_OPS))
        ops = [op for op in FILTER_OPS if op in cond]
        if len(ops) != 1 or set(cond) - {"column", *ops}:
            raise InputError(
                "each filter needs a 'column' and exactly one of: " + ", ".join(FILTER_OPS)
            )
        if ops[0] == "in" and not isinstance(cond["in"], list):
            raise InputError("filter 'in' must be an array")
    return conditions


_THOUSANDS = re.compile(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?")
_DOT_THOUSANDS = re.compile(r"[+-]?\d{1,3}(?:\.\d{3})+(?:,\d+)?")


class AmbiguousComma(InputError):
    """A comma that could be a decimal point."""


def cell_number(cell: str, decimal_comma: bool = False) -> float:
    """Read a CSV cell as a number.

    "1,200" is 1200. With `decimal_comma` (a ';'-separated file, or "decimal": ","),
    "12,5" is 12.5 and "1.234,5" is 1234.5. Without it, a comma that is not a thousands
    separator ("12,5") is refused rather than silently dropped (which read 12,5 as 125).
    """
    text = cell.strip()
    if decimal_comma:
        if _DOT_THOUSANDS.fullmatch(text):
            text = text.replace(".", "")
        text = text.replace(",", ".")
    elif "," in text:
        if not _THOUSANDS.fullmatch(text):
            raise AmbiguousComma(f"'{cell}' has a comma that may be a decimal point")
        text = text.replace(",", "")
    return number(text)


def _same(cell: str, target: Any) -> bool:
    """Equal as numbers when both are numbers (SPSS writes code 1 as "1.00"), else as text."""
    want = str(target).strip()
    if cell == want:
        return True
    try:
        return cell_number(cell) == cell_number(want)
    except InputError:
        return False


def _holds(cond: dict[str, Any], row: dict[str, str | None]) -> bool:
    cell = (row.get(cond["column"]) or "").strip()
    if "equals" in cond:
        return _same(cell, cond["equals"])
    if "not_equals" in cond:
        return not _same(cell, cond["not_equals"])
    if "in" in cond:
        return any(_same(cell, v) for v in cond["in"])
    op = next(op for op in ("gt", "gte", "lt", "lte") if op in cond)
    try:
        value, limit = cell_number(cell), number(cond[op])
    except InputError:
        return False  # a blank or text cell is not in a numeric range
    return {"gt": value > limit, "gte": value >= limit, "lt": value < limit, "lte": value <= limit}[
        op
    ]


@functools.lru_cache(maxsize=4)
def _decoded(path: str, size: int, mtime: float) -> tuple[str, str, str]:
    """(text, encoding, delimiter) of a CSV file. Cached per file version."""
    data = Path(path).read_bytes()
    for encoding in ("utf-8-sig", "cp1252"):
        # Excel's "CSV (Comma delimited)" on Windows writes cp1252, so an en dash in
        # "18 – 24" is byte 0x96, which is not valid UTF-8.
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise DataError(f"{Path(path).name} is neither UTF-8 nor Windows-1252 text")
    header = text.split("\n", 1)[0]
    counts = {d: header.count(d) for d in (",", ";", "\t")}
    delimiter = max(counts, key=lambda d: (counts[d], d == ","))
    return text, encoding, delimiter if counts[delimiter] else ","


def _csv_file(root: str | Path, check: dict[str, Any]) -> tuple[str, str, str]:
    path = inside(root, require(check, "path", str))
    if not path.is_file():
        raise DataError(f"CSV file not found: {check['path']}")
    stat = path.stat()
    if stat.st_size > MAX_CSV_BYTES:
        raise DataError(f"CSV file is larger than {MAX_CSV_BYTES // 1024 // 1024} MiB")
    return _decoded(str(path), stat.st_size, stat.st_mtime)


def _decimal_comma(check: dict[str, Any], delimiter: str) -> bool:
    mark = check.get("decimal")
    if mark is not None and mark not in (",", "."):
        raise InputError('\'decimal\' must be "," or "."')
    return mark == "," or (mark is None and delimiter == ";")


def csv_evidence(root: str | Path, check: dict[str, Any]) -> dict[str, Any]:
    """How the file was read, when that is not the default."""
    try:
        _, encoding, delimiter = _csv_file(root, check)
    except InputError:
        return {}
    out: dict[str, Any] = {}
    if encoding != "utf-8-sig":
        out["encoding"] = "Windows-1252 (not UTF-8)"
    if delimiter != ",":
        out["delimiter"] = delimiter
    if _decimal_comma(check, delimiter):
        out["decimal"] = ","
    return out


def _csv_rows(root: str | Path, check: dict[str, Any], columns: list[str]):
    """(line, row) for every row that passes the filter. Also returns the unfiltered row count."""
    conditions = _conditions(check)
    text, _, delimiter = _csv_file(root, check)
    kept: list[tuple[int, dict[str, str | None]]] = []
    total = 0
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter)
        needed = [*columns, *(c["column"] for c in conditions)]
        for column in needed:
            if reader.fieldnames is None or column not in reader.fieldnames:
                hint = ""
                if reader.fieldnames and len(reader.fieldnames) == 1:
                    hint = " (the header has one column; is the file separated by ';' or tabs?)"
                raise DataError(f"Column '{column}' not found in {check['path']}{hint}")
        for line, row in enumerate(reader, start=2):
            total += 1
            if all(_holds(c, row) for c in conditions):
                kept.append((line, row))
    except csv.Error as exc:
        raise DataError(f"{check['path']} is not a readable CSV file: {exc}") from None
    if conditions and not kept:
        raise DataError(f"The filter matched no rows in {check['path']}")
    return kept, total


def _missing_codes(check: dict[str, Any]) -> list[Any]:
    """`missing_values`: codes such as 9, 99 or 999 to treat as blank (SPSS user-missing)."""
    codes = check.get("missing_values", [])
    if not isinstance(codes, list) or any(isinstance(c, (dict, list, bool)) for c in codes):
        raise InputError("'missing_values' must be an array of numbers or text")
    return codes


def _present(cell: str | None, codes: list[Any]) -> str:
    """The trimmed cell, or "" when it is blank or a missing-value code."""
    text = (cell or "").strip()
    return "" if text and any(_same(text, code) for code in codes) else text


def _numeric(
    rows: list[tuple[int, dict[str, str | None]]],
    column: str,
    check: dict[str, Any],
    root: str | Path = ".",
) -> list[tuple[int, float]]:
    path = check["path"]
    codes = _missing_codes(check)
    decimal_comma = _decimal_comma(check, _csv_file(root, check)[2])
    out = []
    for line, row in rows:
        cell = _present(row.get(column), codes)
        if not cell:
            continue  # blanks and missing-value codes are skipped, and counted in the evidence
        try:
            out.append((line, cell_number(cell, decimal_comma)))
        except AmbiguousComma:
            raise DataError(
                f"{path} line {line}: '{cell}' has a comma that may be a decimal point; "
                'add "decimal": "," to the check if commas are decimal points'
            ) from None
        except InputError:
            raise DataError(f"{path} line {line}: '{cell}' is not a number") from None
    return out


def _csv_column(root: str | Path, check: dict[str, Any]) -> list[float]:
    column = require(check, "column", str)
    rows, _ = _csv_rows(root, check, [column])
    values = [v for _, v in _numeric(rows, column, check, root)]
    if not values:
        raise DataError(f"Column '{column}' has no numeric values")
    return values


def _csv_pair(root: str | Path, check: dict[str, Any]) -> tuple[list[float], list[float]]:
    """Rows where both columns hold a number: y from `column`, x from `column2`."""
    y_col, x_col = require(check, "column", str), require(check, "column2", str)
    rows, _ = _csv_rows(root, check, [y_col, x_col])
    ys = dict(_numeric(rows, y_col, check, root))
    xs = dict(_numeric(rows, x_col, check, root))
    lines = sorted(set(ys) & set(xs))
    if len(lines) < 3:
        raise DataError(f"Fewer than 3 rows have numbers in both '{y_col}' and '{x_col}'")
    return [ys[n] for n in lines], [xs[n] for n in lines]


def _csv_share(root: str | Path, check: dict[str, Any]) -> tuple[float, int, int]:
    """Percent of rows that pass `filter`, out of the rows that pass `within` (default: all).

    Only rows with something in `column` are counted, so a blank is neither in the numerator
    nor the denominator. `column` may hold text.
    """
    column = require(check, "column", str)
    conditions = _conditions(check)
    if not conditions:
        raise InputError("op 'share' needs a filter")
    scope = {**check, "filter": check.get("within")}
    rows, _ = _csv_rows(root, scope, [column, *(c["column"] for c in conditions)])
    codes = _missing_codes(check)
    counted = [row for _, row in rows if _present(row.get(column), codes)]
    if not counted:
        raise DataError(f"Column '{column}' has no values in the rows counted")
    matched = sum(1 for row in counted if all(_holds(c, row) for c in conditions))
    reported = check.get("reported")
    if matched == 0 and not (reported is not None and _is_zero(reported)):
        # A filter value that never occurs ("Yes" vs "yes") would otherwise come out as a
        # confident 0% and a MISMATCH against a correct figure.
        raise DataError(
            f"The filter matched none of the {len(counted)} rows counted (rows_matching 0); "
            "check the filter value against the data"
        )
    return 100 * matched / len(counted), matched, len(counted)


def _is_zero(value: Any) -> bool:
    try:
        return reported_number(value) == 0
    except InputError:
        return False


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the incomplete beta function (modified Lentz)."""
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 500):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-14:
            break
    return h


def betainc(a: float, b: float, x: float) -> float:
    """Regularised incomplete beta function I_x(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    log_front = (
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x)
    )
    front = math.exp(log_front)
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def t_two_sided_p(t: float, df: float) -> float:
    """Two-sided p-value of Student's t with `df` degrees of freedom (df need not be whole)."""
    return betainc(df / 2.0, 0.5, df / (df + t * t))


def welch(a: list[float], b: list[float]) -> tuple[float, float]:
    """Welch's t statistic for mean(a) - mean(b), and its degrees of freedom."""
    va, vb = statistics.variance(a) / len(a), statistics.variance(b) / len(b)
    if va + vb == 0:
        raise DataError("Both groups are constant, so the t statistic is undefined")
    t = (statistics.fmean(a) - statistics.fmean(b)) / math.sqrt(va + vb)
    df = (va + vb) ** 2 / (va**2 / (len(a) - 1) + vb**2 / (len(b) - 1))
    return t, df


def _csv_groups(root: str | Path, check: dict[str, Any]) -> tuple[list[float], list[float]]:
    """The numbers in `column` for each of the two `groups` of `group_column`."""
    column = require(check, "column", str)
    group_column = require(check, "group_column", str)
    names = require(check, "groups", list)
    if len(names) != 2 or names[0] == names[1]:
        raise InputError("'groups' must name two different groups")
    rows, _ = _csv_rows(root, check, [column, group_column])
    out = []
    for name in names:
        chosen = [r for r in rows if _same((r[1].get(group_column) or "").strip(), name)]
        values = [v for _, v in _numeric(chosen, column, check, root)]
        if len(values) < 2:
            raise DataError(f"Group '{name}' has fewer than 2 numbers in '{column}'")
        out.append(values)
    return out[0], out[1]


def gammaincc(a: float, x: float) -> float:
    """Regularised upper incomplete gamma function Q(a, x)."""
    if x <= 0.0:
        return 1.0
    log_front = -x + a * math.log(x) - math.lgamma(a)
    if x < a + 1.0:
        term = total = 1.0 / a
        ap = a
        for _ in range(1000):
            ap += 1.0
            term *= x / ap
            total += term
            if abs(term) < abs(total) * 1e-15:
                break
        return max(0.0, 1.0 - total * math.exp(log_front))
    tiny = 1e-300
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b
    h = d
    for i in range(1, 1000):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = b + an / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-15:
            break
    return math.exp(log_front) * h


def chi_square(table: list[list[float]], yates: bool = False) -> dict[str, Any]:
    """Pearson chi-square test of independence for an r x c table of counts."""
    if len(table) < 2 or any(len(row) != len(table[0]) for row in table) or len(table[0]) < 2:
        raise DataError("A chi-square table needs at least 2 rows and 2 columns of equal length")
    if any(cell < 0 for row in table for cell in row):
        raise DataError("A chi-square table cannot hold negative counts")
    row_totals = [sum(row) for row in table]
    col_totals = [sum(col) for col in zip(*table, strict=True)]
    n = sum(row_totals)
    if n == 0 or 0 in row_totals or 0 in col_totals:
        raise DataError("A row or column of the table is empty, so chi-square is undefined")
    correct = yates and len(table) == 2 and len(table[0]) == 2
    stat = 0.0
    small = 0
    for i, row in enumerate(table):
        for j, observed in enumerate(row):
            expected = row_totals[i] * col_totals[j] / n
            small += expected < 5
            diff = abs(observed - expected)
            if correct:
                diff = max(0.0, diff - 0.5)
            stat += diff * diff / expected
    df = (len(table) - 1) * (len(table[0]) - 1)
    k = min(len(table), len(table[0])) - 1
    return {
        "chi2": stat,
        "df": float(df),
        "p": gammaincc(df / 2.0, stat / 2.0),
        "cramers_v": math.sqrt(stat / (n * k)),
        "n": n,
        "cells_expected_below_5": small,
        "cells": len(table) * len(table[0]),
        "yates": correct,
    }


def _csv_crosstab(root: str | Path, check: dict[str, Any]) -> dict[str, Any]:
    """Counts of `column` (rows) by `column2` (columns), blanks and missing codes left out."""
    row_col, col_col = require(check, "column", str), require(check, "column2", str)
    rows, _ = _csv_rows(root, check, [row_col, col_col])
    codes = _missing_codes(check)
    row_keys: list[str] = []
    col_keys: list[str] = []
    counts: dict[tuple[str, str], int] = {}

    def key(value: str, keys: list[str]) -> str:
        for existing in keys:
            if _same(existing, value):
                return existing
        keys.append(value)
        return value

    for _, row in rows:
        a, b = _present(row.get(row_col), codes), _present(row.get(col_col), codes)
        if a and b:
            pair = (key(a, row_keys), key(b, col_keys))
            counts[pair] = counts.get(pair, 0) + 1
    table = [[float(counts.get((r, c), 0)) for c in col_keys] for r in row_keys]
    return {"table": table, "rows": row_keys, "columns": col_keys}


def _chi2(check: dict[str, Any], root: str | Path) -> tuple[float, dict[str, Any]]:
    stat = check.get("stat", "chi2")
    if stat not in CHI2_STATS:
        raise InputError("chi2 'stat' must be one of: " + ", ".join(CHI2_STATS))
    correction = check.get("correction")
    if correction not in (None, "yates"):
        raise InputError("chi2 'correction' must be \"yates\" or left out")
    if "table" in check:
        raw = require(check, "table", list)
        if not raw or not all(isinstance(row, list) for row in raw):
            raise InputError("chi2 'table' must be an array of rows of counts")
        table = [[number(cell) for cell in row] for row in raw]
        layout: dict[str, Any] = {"table": table}
    else:
        layout = _csv_crosstab(root, check)
        layout.update(file=check["path"], column=check["column"], column2=check["column2"])
        table = layout["table"]
    result = chi_square(table, correction == "yates")
    evidence = {
        **layout,
        "stat": stat,
        "n": result["n"],
        "df": int(result["df"]),
        "chi2": round(result["chi2"], 6),
        "p": result["p"],
        "cramers_v": round(result["cramers_v"], 6),
        "cells_expected_below_5": result["cells_expected_below_5"],
    }
    if result["yates"]:
        evidence["correction"] = "yates"
    if result["cells_expected_below_5"] > 0.2 * result["cells"]:
        evidence["note"] = (
            "more than 20% of cells have an expected count below 5; "
            "Fisher's exact test may be the right test"
        )
    return result[stat], evidence


_CELL = re.compile(r"^\s*(\d+(?:\.0+)?)\s*\(\s*(\d+(?:\.\d+)?)\s*%?\s*\)\s*$")


def _n_pct(value: Any, where: str) -> tuple[float, float, int | None]:
    """Read an "n (%)" cell: "6 (1.4)", "6 (1.4%)", [6, 1.4] or {"n": 6, "pct": 1.4}.

    Returns n, percent and the number of decimals the percent was written with.
    """
    if isinstance(value, str):
        match = _CELL.match(value)
        if not match:
            raise InputError(f"{where}: '{value}' is not an 'n (%)' cell such as \"6 (1.4)\"")
        return float(match.group(1)), float(match.group(2)), len(match.group(2).partition(".")[2])
    if isinstance(value, list) and len(value) == 2:
        return number(value[0]), reported_number(value[1]), None
    if isinstance(value, dict) and set(value) == {"n", "pct"}:
        return number(value["n"]), reported_number(value["pct"]), None
    raise InputError(f'{where}: give \'n (%)\' as "6 (1.4)", [6, 1.4] or {{"n": 6, "pct": 1.4}}')


def _frequency(
    check: dict[str, Any], root: str | Path, single: bool
) -> tuple[bool, dict[str, Any]]:
    """Check the n and % of each category of a frequency table (or one "n (%)" cell).

    With `path` and `column`, n and % are recounted from the data (blanks and
    `missing_values` left out of the denominator). Without data, each % is recomputed from
    its n and the total (`total`, or the sum of the n's), and the %s must add to 100.
    """
    if single:
        cell = check.get("reported")
        entries = [(check.get("category"), cell)]
    else:
        raw = check.get("reported")
        if isinstance(raw, dict) and raw:
            entries = list(raw.items())
        elif (
            isinstance(raw, list)
            and raw
            and all(isinstance(item, list) and len(item) == 2 for item in raw)
        ):
            entries = [(item[0], item[1]) for item in raw]
        else:
            raise InputError(
                "frequency 'reported' must map each category to its 'n (%)', "
                'e.g. {"Male": "120 (29.3)", "Female": "290 (70.7)"}'
            )
    parsed = [(category, *_n_pct(value, f"category {category!r}")) for category, value in entries]
    default_decimals = check.get("decimals")
    if default_decimals is not None and (
        type(default_decimals) is not int or not 0 <= default_decimals <= 12
    ):
        raise InputError("decimals must be an integer from 0 to 12")
    total = number(check["total"]) if "total" in check else None
    issues: list[str] = []
    data_counts: dict[str, int] | None = None
    if "path" in check:
        column = require(check, "column", str)
        if single and check.get("category") is None:
            raise InputError("n_pct with a CSV needs the 'category' to count")
        rows, _ = _csv_rows(root, check, [column])
        codes = _missing_codes(check)
        data_counts = {}
        for _, row in rows:
            cell = _present(row.get(column), codes)
            if cell:
                match = next((k for k in data_counts if _same(k, cell)), cell)
                data_counts[match] = data_counts.get(match, 0) + 1
        denominator = float(sum(data_counts.values()))
        if not denominator:
            raise DataError(f"Column '{column}' has no values in the rows counted")
        if total is not None and total != denominator:
            issues.append(f"the data has {denominator:g} answers, not the total {total:g}")
    else:
        if single and total is None:
            raise InputError("n_pct needs 'total' (the column n) or a CSV 'path' and 'column'")
        denominator = total if total is not None else sum(n for _, n, _, _ in parsed)
        if denominator <= 0:
            raise InputError("frequency total must be greater than 0")
    rows_out = []
    for category, n, pct, written in parsed:
        decimals = written if written is not None else default_decimals
        allowed = 0.5 * 10 ** -(decimals if decimals is not None else 1) + 1e-9
        expected_n = n
        if data_counts is not None:
            match = next((k for k in data_counts if _same(k, category)), None)
            expected_n = float(data_counts.get(match, 0)) if match is not None else 0.0
            if expected_n != n:
                issues.append(f"{category}: n is {expected_n:g} in the data, not {n:g}")
        expected_pct = 100 * expected_n / denominator
        if abs(expected_pct - pct) > allowed:
            issues.append(
                f"{category}: % is {expected_pct:.{decimals if decimals is not None else 1}f}, not {pct:g}"
            )
        rows_out.append(
            {
                "category": category,
                "reported_n": n,
                "reported_pct": pct,
                "expected_n": expected_n,
                "expected_pct": round(expected_pct, 4),
            }
        )
    if not single:
        if data_counts is not None:
            listed = [c for c, *_ in parsed]
            for value, count in data_counts.items():
                if not any(_same(value, c) for c in listed):
                    issues.append(
                        f"category {value!r} ({count} answers) is in the data but not in the table"
                    )
        pct_sum = sum(pct for _, _, pct, _ in parsed)
        written = [w for _, _, _, w in parsed if w is not None] or [default_decimals or 1]
        slack = 0.5 * 10 ** -max(written) * len(parsed) + 1e-9
        if abs(pct_sum - 100) > slack:
            issues.append(f"the percentages add to {pct_sum:g}, not 100")
        n_sum = sum(n for _, n, _, _ in parsed)
        if total is not None and n_sum != total:
            issues.append(f"the n's add to {n_sum:g}, not the total {total:g}")
    evidence = {"denominator": denominator, "categories": rows_out, "issues": issues}
    if "path" in check:
        evidence.update(file=check["path"], column=check["column"])
    return not issues, evidence


def _trend(check: dict[str, Any], root: str | Path) -> tuple[bool, dict[str, Any]]:
    """Does a pattern over ordered periods hold? `periods` are values of `period_column`; each
    period's total (or `agg` mean) of `column` is compared with the next."""
    column = require(check, "column", str)
    period_column = require(check, "period_column", str)
    periods = require(check, "periods", list)
    pattern = require(check, "pattern", str)
    if pattern not in PATTERNS:
        raise InputError("trend pattern must be one of: " + ", ".join(PATTERNS))
    agg = check.get("agg", "sum")
    if agg not in ("sum", "mean"):
        raise InputError("trend agg must be 'sum' or 'mean'")
    if len(periods) < (3 if pattern in ("peak", "trough") else 2) or len(set(periods)) != len(
        periods
    ):
        raise InputError("trend needs distinct periods: at least 2, or 3 for peak and trough")
    rows, _ = _csv_rows(root, check, [column, period_column])
    totals: dict[str, float] = {}
    for period in periods:
        chosen = [r for r in rows if _same((r[1].get(period_column) or "").strip(), period)]
        values = [v for _, v in _numeric(chosen, column, check, root)]
        if not values:
            raise DataError(f"No numbers in '{column}' for period '{period}'")
        totals[str(period)] = AGGREGATES[agg](values)
    series = list(totals.values())
    if pattern == "rising":
        holds = all(x < y for x, y in pairwise(series))
    elif pattern == "falling":
        holds = all(x > y for x, y in pairwise(series))
    else:
        at = str(require(check, "at", str))
        if at not in totals:
            raise InputError("trend 'at' must be one of the periods")
        others = [v for k, v in totals.items() if k != at]
        holds = (
            all(totals[at] > v for v in others)
            if pattern == "peak"
            else all(totals[at] < v for v in others)
        )
    evidence = {"pattern": pattern, "agg": agg, "totals": totals, "pattern_holds": holds}
    if "at" in check:
        evidence["at"] = check["at"]
    return holds, evidence


def recalculate(kind: str, check: dict[str, Any], root: str | Path) -> tuple[float, dict[str, Any]]:
    """Return (expected value, extra evidence) for one check."""
    if kind == "percentage":
        top, bottom = number(check["numerator"]), number(check["denominator"])
        if bottom <= 0 or not 0 <= top <= bottom:
            raise InputError("percentage needs 0 <= numerator <= denominator and denominator > 0")
        return 100 * top / bottom, {}
    if kind == "ratio":
        top, bottom = number(check["numerator"]), number(check["denominator"])
        if bottom == 0:
            raise InputError("ratio needs a non-zero denominator")
        return top / bottom, {}
    if kind == "difference":
        return number(check["a"]) - number(check["b"]), {}
    if kind == "percent_change":
        old, new = number(check["old"]), number(check["new"])
        if old == 0:
            raise InputError("percent_change needs a non-zero old value")
        return (new - old) / abs(old) * 100, {}
    if kind in AGGREGATES:
        values = _values(check)
        if kind in NEEDS_TWO and len(values) < 2:
            raise InputError(f"'{kind}' needs at least 2 values")
        return AGGREGATES[kind](values), {"n": len(check["values"])}
    if kind == "chi2":
        return _chi2(check, root)
    if kind == "csv":
        op = require(check, "op", str)
        if op not in CSV_OPS:
            raise InputError("csv op must be one of: " + ", ".join(CSV_OPS))
        evidence: dict[str, Any] = {"file": check["path"], "column": check["column"], "op": op}
        for key in ("filter", "within"):
            if check.get(key) is not None:
                evidence[key] = check[key]
        if op == "share":
            value, matched, total = _csv_share(root, check)
            return value, {**evidence, "rows_matching": matched, "rows_used": total}
        if op in ("pearson", "slope"):
            ys, xs = _csv_pair(root, check)
            evidence.update(column2=check["column2"], rows_used=len(ys))
            if op == "pearson":
                try:
                    return statistics.correlation(xs, ys), evidence
                except statistics.StatisticsError:
                    raise DataError(
                        "A column is constant, so the correlation is undefined"
                    ) from None
            try:
                return statistics.linear_regression(xs, ys).slope, evidence
            except statistics.StatisticsError:
                raise DataError("'column2' is constant, so the slope is undefined") from None
        if op in ("welch_t", "welch_p"):
            first, second = _csv_groups(root, check)
            t, df = welch(first, second)
            evidence.update(
                group_column=check["group_column"],
                groups=check["groups"],
                n=[len(first), len(second)],
                df=round(df, 3),
            )
            if op == "welch_t":
                return t, evidence
            tails = check.get("tails", 2)
            if tails not in (1, 2):
                raise InputError("tails must be 1 or 2")
            p = t_two_sided_p(t, df)
            evidence["tails"] = tails
            return (p if tails == 2 else p / 2), evidence
        if op == "count":
            # Counting rows needs no numbers: the n of "18 – 24" in a text column.
            column = require(check, "column", str)
            rows, _ = _csv_rows(root, check, [column])
            codes = _missing_codes(check)
            used = sum(1 for _, row in rows if _present(row.get(column), codes))
            return float(used), {**evidence, "rows_used": used}
        values = _csv_column(root, check)
        if op in NEEDS_TWO and len(values) < 2:
            raise DataError(f"'{op}' needs at least 2 numbers in '{check['column']}'")
        return AGGREGATES[op](values), {**evidence, "rows_used": len(values)}
    if kind == "match":
        return number(check["source_value"]), {}
    raise InputError(f"Unknown check type: {kind}")


def tolerance_for(check: dict[str, Any]) -> float:
    """`decimals` means 'the report rounded to this many places', so allow half a unit."""
    if "decimals" in check:
        decimals = check["decimals"]
        if type(decimals) is not int or not 0 <= decimals <= 12:
            raise InputError("decimals must be an integer from 0 to 12")
        return 0.5 * 10**-decimals + 1e-12
    tolerance = number(check.get("tolerance", DEFAULT_TOLERANCE))
    if tolerance < 0:
        raise InputError("tolerance must not be negative")
    return tolerance


def rounded(value: float, decimals: int) -> str:
    quantum = Decimal(1).scaleb(-decimals)
    return str(Decimal(repr(value)).quantize(quantum, rounding=ROUND_HALF_UP))


def _one(check: Any, root: str | Path) -> dict[str, Any]:
    """The finding for one check. DataError becomes an ERROR finding on this check."""
    kind = require(check, "type", str)
    label = check.get("label")
    lineage = check.get("lineage", [])
    if kind in ("trend", "frequency", "n_pct"):
        try:
            if kind == "trend":
                holds, extra = _trend(check, root)
                message = "Recalculated from the supplied data."
            else:
                holds, extra = _frequency(check, root, single=kind == "n_pct")
                message = (
                    "Recalculated from the supplied data." if holds else "; ".join(extra["issues"])
                )
        except KeyError as exc:
            raise InputError(f"missing {exc.args[0]!r}") from None
        except DataError as exc:
            return finding("ERROR", str(exc), type=kind, label=label, lineage=lineage)
        if "path" in check:
            extra.update(csv_evidence(root, check))
        return finding(
            "PASS" if holds else "MISMATCH",
            message,
            type=kind,
            label=label,
            lineage=lineage,
            **extra,
        )
    if "reported" not in check:
        raise InputError("missing 'reported' (the number the report gives)")
    reported = reported_number(check["reported"])
    try:
        expected, extra = recalculate(kind, check, root)
    except KeyError as exc:
        raise InputError(f"missing {exc.args[0]!r}") from None
    except DataError as exc:
        # The checks file is fine; this check's data is not. Say so and carry on.
        return finding(
            "ERROR", str(exc), type=kind, reported=reported, label=label, lineage=lineage
        )
    except statistics.StatisticsError as exc:
        return finding(
            "ERROR", str(exc), type=kind, reported=reported, label=label, lineage=lineage
        )
    if "path" in check:
        extra.update(csv_evidence(root, check))
    tolerance = tolerance_for(check)
    passed = abs(expected - reported) <= tolerance
    evidence: dict[str, Any] = {
        "type": kind,
        "reported": reported,
        "expected": expected,
        "difference": reported - expected,
        "tolerance": tolerance,
        "label": label,
        "lineage": lineage,
        **extra,
    }
    if "decimals" in check:
        evidence["expected_rounded"] = rounded(expected, check["decimals"])
    return finding(
        "PASS" if passed else "MISMATCH", "Recalculated from the supplied data.", **evidence
    )


def dataproof(data: dict[str, Any], root: str | Path = ".") -> dict[str, Any]:
    checks = require(data, "checks", list)
    out: list[dict[str, Any]] = []
    for index, check in enumerate(checks):
        try:
            out.append(_one(check, root))
        except InputError as exc:
            # A malformed check still stops the run, but now says which check it was.
            name = check.get("label") or check.get("type") if isinstance(check, dict) else None
            raise InputError(
                f"Check {index + 1}" + (f" ({name})" if name else "") + f": {exc}"
            ) from None
    if not checks:
        out.append(finding("NEEDS_REVIEW", "No checks were supplied."))
    errored = sum(1 for f in out if f["status"] == "ERROR")
    return report(
        "DataProof",
        out,
        coverage=coverage(
            "checks",
            len(checks),
            len(checks) - errored,
            {"data_unusable": errored},
            notes=[
                "only the claims written as checks were examined; claims with no check "
                "(for example a paired test or a regression coefficient) were not"
            ],
        ),
        scope="recalculation only; does not judge whether the right quantity was reported",
    )
