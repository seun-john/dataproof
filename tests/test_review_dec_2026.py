"""Regression tests for the December 2026 review (survey data exported from Excel and SPSS)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dataproof.checks import chi_square, dataproof, gammaincc
from dataproof.cli import main
from dataproof.core import InputError


def one(check: dict[str, Any], root: Path | str = ".") -> dict[str, Any]:
    return dataproof({"checks": [check]}, root)["findings"][0]


def csv_check(**extra: Any) -> dict[str, Any]:
    return {"type": "csv", "path": "d.csv", **extra}


# Bug 1: Excel on Windows saves CSV as Windows-1252.
def test_windows_1252_csv_is_read_and_said_so(tmp_path: Path) -> None:
    (tmp_path / "d.csv").write_bytes("age_group,score\n18 – 24,4\n25 – 34,6\n".encode("cp1252"))
    f = one(csv_check(column="score", op="mean", reported=5), tmp_path)
    assert f["status"] == "PASS"
    assert "1252" in f["evidence"]["encoding"]
    count = one(
        csv_check(
            column="age_group",
            op="count",
            filter={"column": "age_group", "equals": "18 – 24"},
            reported=1,
        ),
        tmp_path,
    )
    assert count["status"] == "PASS"


def test_undecodable_csv_is_an_error_on_that_check_only(tmp_path: Path) -> None:
    (tmp_path / "d.csv").write_bytes(b"a\n\x81\x8d\n")
    result = dataproof(
        {
            "checks": [
                csv_check(column="a", op="count", reported=1),
                {"type": "mean", "values": [1, 2], "reported": 1.5},
            ]
        },
        tmp_path,
    )
    assert [f["status"] for f in result["findings"]] == ["ERROR", "PASS"]


# Bug 2: SPSS writes code 1 as "1.00".
def test_spss_decimal_codes_match_whole_number_filters(tmp_path: Path) -> None:
    (tmp_path / "d.csv").write_text("utilised,group\n1.00,1.00\n0.00,2.00\n1.00,2.00\n0.00,1.00\n")
    share = one(
        csv_check(
            column="utilised",
            op="share",
            filter={"column": "utilised", "equals": "1"},
            reported=50.0,
        ),
        tmp_path,
    )
    assert share["status"] == "PASS" and share["evidence"]["rows_matching"] == 2
    within = one(
        csv_check(
            column="utilised",
            op="share",
            filter={"column": "utilised", "in": [1]},
            within={"column": "group", "not_equals": 2},
            reported=50.0,
        ),
        tmp_path,
    )
    assert within["status"] == "PASS"


def test_share_filter_that_matches_nothing_is_an_error_not_zero(tmp_path: Path) -> None:
    (tmp_path / "d.csv").write_text("answer\nYes\nNo\n")
    f = one(
        csv_check(
            column="answer", op="share", filter={"column": "answer", "equals": "yes"}, reported=50
        ),
        tmp_path,
    )
    assert f["status"] == "ERROR" and "rows_matching 0" in f["message"]
    zero = one(
        csv_check(
            column="answer", op="share", filter={"column": "answer", "equals": "Maybe"}, reported=0
        ),
        tmp_path,
    )
    assert zero["status"] == "PASS"


# Bug 3: decimal commas were read as thousands separators.
def test_decimal_comma_is_refused_unless_declared(tmp_path: Path) -> None:
    (tmp_path / "d.csv").write_text('score\n"12,5"\n"13,5"\n"14,0"\n')
    f = one(csv_check(column="score", op="mean", reported=13.3, decimals=1), tmp_path)
    assert f["status"] == "ERROR" and "decimal point" in f["message"] and "line 2" in f["message"]
    ok = one(csv_check(column="score", op="mean", reported=13.3, decimals=1, decimal=","), tmp_path)
    assert ok["status"] == "PASS" and ok["evidence"]["decimal"] == ","


def test_semicolon_csv_is_read_with_decimal_commas(tmp_path: Path) -> None:
    (tmp_path / "d.csv").write_text("sex;score\nF;12,5\nM;1.234,5\n")
    f = one(csv_check(column="score", op="sum", reported=1247), tmp_path)
    assert f["status"] == "PASS" and f["evidence"]["delimiter"] == ";"


def test_thousands_commas_still_work(tmp_path: Path) -> None:
    (tmp_path / "d.csv").write_text('amount\n"1,200"\n"12,345.5"\n')
    assert one(csv_check(column="amount", op="sum", reported=13545.5), tmp_path)["status"] == "PASS"


# Bug 4: counting a text category.
def test_count_of_a_text_category(tmp_path: Path) -> None:
    (tmp_path / "d.csv").write_text("sex\nFemale\nMale\nFemale\n\n")
    f = one(
        csv_check(
            column="sex", op="count", filter={"column": "sex", "equals": "Female"}, reported=2
        ),
        tmp_path,
    )
    assert f["status"] == "PASS"
    assert one(csv_check(column="sex", op="count", reported=3), tmp_path)["status"] == "PASS"


# Bug 5: errors name the check; "52.4%" is accepted.
def test_malformed_check_error_names_the_check() -> None:
    checks = [
        {"type": "mean", "values": [1, 2], "reported": 1.5},
        {"type": "percentage", "numerator": 1, "denominator": 2, "label": "Rate"},
    ]
    with pytest.raises(InputError, match=r"^Check 2 \(Rate\): missing 'reported'"):
        dataproof({"checks": checks})
    with pytest.raises(InputError, match=r"^Check 1 \(sum\)"):
        dataproof({"checks": [{"type": "sum", "values": ["x"], "reported": 1}]})


def test_reported_percent_sign_is_accepted() -> None:
    f = one({"type": "percentage", "numerator": 215, "denominator": 410, "reported": "52.4%"})
    assert f["status"] == "PASS" and f["evidence"]["reported"] == 52.4


# Bug 6: the HTML report shows label and numbers.
def test_html_report_lists_label_reported_and_recalculated(tmp_path: Path) -> None:
    src = tmp_path / "c.json"
    src.write_text(
        json.dumps(
            {"checks": [{"type": "mean", "values": [2, 4], "reported": 3.5, "label": "Mean age"}]}
        )
    )
    page = tmp_path / "r.html"
    assert main(["check", str(src), "-o", str(tmp_path / "r.json"), "--html", str(page)]) == 0
    table = page.read_text(encoding="utf-8").split("<h2>")[0]
    assert "Mean age" in table and "3.5" in table and "<td>3</td>" in table
    assert "Recalculated</th>" in table


# Real-use: SPSS user-missing codes.
def test_missing_value_codes_are_left_out(tmp_path: Path) -> None:
    (tmp_path / "d.csv").write_text("likert\n4\n2\n99\n3\n")
    f = one(csv_check(column="likert", op="mean", reported=3, missing_values=[99]), tmp_path)
    assert f["status"] == "PASS" and f["evidence"]["rows_used"] == 3


def test_semicolon_file_without_declared_delimiter_gets_a_hint(tmp_path: Path) -> None:
    (tmp_path / "d.csv").write_text("a|b\n1|2\n")
    f = one(csv_check(column="a", op="sum", reported=1), tmp_path)
    assert f["status"] == "ERROR" and "one column" in f["message"]


def test_unreadable_csv_structure_is_an_error_not_a_crash(tmp_path: Path) -> None:
    (tmp_path / "d.csv").write_text('a\n"' + "x" * 200_000 + '"\n')
    f = one(csv_check(column="a", op="count", reported=1), tmp_path)
    assert f["status"] == "ERROR" and "not a readable CSV" in f["message"]


# Missing features: SD, IQR, chi-square, n (%) cells and frequency tables.
def test_standard_deviation_and_iqr() -> None:
    values = [2, 4, 4, 4, 5, 5, 7, 9]
    assert (
        one({"type": "sd", "values": values, "reported": 2.14, "decimals": 2})["status"] == "PASS"
    )
    assert (
        one({"type": "iqr", "values": values, "reported": 2.5, "decimals": 2})["status"] == "PASS"
    )
    with pytest.raises(InputError):
        one({"type": "sd", "values": [3], "reported": 0})


def test_csv_standard_deviation(tmp_path: Path) -> None:
    (tmp_path / "d.csv").write_text("score\n2\n4\n4\n4\n5\n5\n7\n9\n")
    f = one(csv_check(column="score", op="sd", reported=2.1, decimals=1), tmp_path)
    assert f["status"] == "PASS"


def test_chi_square_matches_reference_values() -> None:
    result = chi_square([[10, 20], [20, 10]])
    assert result["chi2"] == pytest.approx(6.666667, abs=1e-6)
    assert result["p"] == pytest.approx(0.0098232, abs=1e-6)
    assert result["cramers_v"] == pytest.approx(1 / 3, abs=1e-9)
    assert chi_square([[10, 20], [20, 10]], yates=True)["chi2"] == pytest.approx(5.4)
    assert gammaincc(1.5, 7.815 / 2) == pytest.approx(0.05, abs=1e-4)  # df 3 critical value
    assert gammaincc(2.0, 9.488 / 2) == pytest.approx(0.05, abs=1e-4)  # df 4 critical value


def test_chi_square_check_from_table_and_from_csv(tmp_path: Path) -> None:
    table = [[10, 20], [20, 10]]
    for stat, reported, decimals in (("chi2", 6.67, 2), ("p", 0.0098, 4), ("df", 1, 0)):
        f = one(
            {
                "type": "chi2",
                "table": table,
                "stat": stat,
                "reported": reported,
                "decimals": decimals,
            }
        )
        assert f["status"] == "PASS", (stat, f)
    rows = ["sex,utilised"] + ["1.00,1.00"] * 10 + ["1,0"] * 20 + ["2,1"] * 20 + ["2.00,0.00"] * 10
    (tmp_path / "d.csv").write_text("\n".join(rows) + "\n")
    f = one(
        csv_check(
            type="chi2",
            column="sex",
            column2="utilised",
            stat="cramers_v",
            reported=0.333,
            decimals=3,
        ),
        tmp_path,
    )
    assert f["status"] == "PASS" and f["evidence"]["n"] == 60
    assert f["evidence"]["table"] == [[10.0, 20.0], [20.0, 10.0]]


def test_n_pct_cell_is_checked_against_its_total() -> None:
    assert one({"type": "n_pct", "reported": "6 (1.5)", "total": 410})["status"] == "PASS"
    bad = one({"type": "n_pct", "reported": "6 (1.4)", "total": 410})
    assert bad["status"] == "MISMATCH" and "1.5" in bad["message"]


def test_frequency_table_from_data(tmp_path: Path) -> None:
    (tmp_path / "d.csv").write_text("sex\n" + "Female\n" * 3 + "Male\n" + "\n")
    good = {"type": "frequency", "path": "d.csv", "column": "sex"}
    assert (
        one({**good, "reported": {"Female": "3 (75.0)", "Male": "1 (25.0)"}}, tmp_path)["status"]
        == "PASS"
    )
    bad = one({**good, "reported": {"Female": "3 (75.0)", "Male": "2 (25.0)"}}, tmp_path)
    assert bad["status"] == "MISMATCH" and "Male: n is 1" in bad["message"]
    missing = one({**good, "reported": {"Female": "3 (75.0)"}}, tmp_path)
    assert missing["status"] == "MISMATCH" and "'Male'" in missing["message"]


def test_frequency_table_without_data_checks_its_own_arithmetic() -> None:
    ok = {"Yes": "215 (52.4)", "No": "195 (47.6)"}
    assert one({"type": "frequency", "reported": ok, "total": 410})["status"] == "PASS"
    sums = one({"type": "frequency", "reported": {"Yes": "215 (52.4)", "No": "195 (48.6)"}})
    assert sums["status"] == "MISMATCH" and "add to 101" in sums["message"]
