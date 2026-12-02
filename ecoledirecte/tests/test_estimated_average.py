import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

FILTER = Path(__file__).resolve().parents[1] / "estimated_average.jq"


def calculate(notes, *, subject="MATHS", period="A001", sub="", **root):
    executable = shutil.which("jq")
    if executable is None:
        pytest.fail("jq is required to validate the documented average filter")
    result = subprocess.run(
        [
            executable,
            "-c",
            "--arg",
            "subject",
            subject,
            "--arg",
            "period",
            period,
            "--arg",
            "sub",
            sub,
            "-f",
            str(FILTER),
        ],
        input=json.dumps({"ok": True, "data": {"notes": notes}, **root}),
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(result.stdout)


def note(grade, maximum="20", coef="1", **extra):
    return {
        "id": 1,
        "subject_code": "MATHS",
        "period_code": "A001",
        "sub_subject_code": None,
        "grade": grade,
        "out_of": maximum,
        "coef": coef,
        "non_significant": False,
        **extra,
    }


def test_comma_decimals_whitespace_and_coefficients_are_normalized():
    data = calculate([note(" 8,5 ", "10", "0.33"), note("12", "20", "1.5")])["data"]
    assert data["estimated_average"] == 12.9
    assert data["estimated"] is True and data["notes_used"] == 2


@pytest.mark.parametrize(
    "bad",
    [
        note("Abs "),
        note("NaN"),
        note("Infinity"),
        note("12", "0"),
        note("12", "?"),
        note("12", "NaN"),
        note("12", coef="0"),
        note("12", coef="NaN"),
        note("12", coef=""),
        note("12", non_significant=True),
    ],
)
def test_excluded_values_are_reported_without_changing_the_mean(bad):
    data = calculate([note("14,5"), bad])["data"]
    assert data["estimated_average"] == 14.5
    assert data["notes_used"] == 1
    assert len(data["excluded_notes"]) == 1
    assert data["excluded_notes"][0]["reason"]


def test_subject_period_and_subsubject_filters_are_exact():
    result = calculate(
        [
            note("12", sub_subject_code="OR"),
            note("20", sub_subject_code="EC"),
            note("0", subject_code="OTHER"),
            note("1", period_code="A002"),
        ],
        sub="OR",
    )
    assert result["data"]["estimated_average"] == 12
    assert result["data"]["notes_used"] == 1


def test_no_usable_note_produces_null_rather_than_zero():
    assert calculate([note("Abs ")])["data"]["estimated_average"] is None
    assert calculate([])["data"]["estimated_average"] is None


def test_blank_period_aggregates_all_periods_without_inventing_an_annual_period():
    result = calculate(
        [note("12"), note("20", period_code="A002"), note("0", subject_code="OTHER")],
        period="",
    )["data"]
    assert result["estimated_average"] == 16
    assert result["notes_used"] == 2
    assert result["period_code"] is None
    assert result["scope"] == "school_year"


def test_explicit_annual_code_does_not_silently_include_other_periods():
    result = calculate([note("12"), note("20", period_code="A002")], period="A999Z")[
        "data"
    ]
    assert result["estimated_average"] is None and result["notes_used"] == 0
    assert result["scope"] == "period"


def test_api_errors_and_warnings_are_preserved():
    error = {"ok": False, "error": "Unavailable", "code": "LOGIN_BACKOFF"}
    assert calculate([], **error) == {**error, "data": {"notes": []}}
    assert calculate([note("14")], warnings=[{"code": "PARTIAL"}])["warnings"] == [
        {"code": "PARTIAL"}
    ]


def test_inline_filter_in_the_llm_guide_matches_the_tested_program():
    guide = (FILTER.parents[1] / "LLM_ECOLEDIRECTE_USAGE.md").read_text()
    blocks = re.findall(r"```jq\n(.*?)\n```", guide, re.DOTALL)
    assert blocks == [FILTER.read_text().rstrip()]
