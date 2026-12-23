"""Number inputs in a household must be numbers."""

import copy
import math

import pytest

from policyengine_household_api.country import COUNTRIES
from policyengine_household_api.utils.number_inputs import (
    NumberInputError,
    parse_number_text,
    read_number_inputs,
)

HOUSEHOLD = {
    "people": {
        "abc": {
            "age": {"2026": 40},
            "employment_income": {"2026": "1200", "2027": None},
            "is_disabled": {"2026": True},
        }
    },
    "households": {
        "home": {
            "members": ["abc"],
            "state_name": {"2026": "CA"},
            "county_fips": {"2026": "06037"},
        }
    },
    "axes": [[{"name": "employment_income", "min": 0, "max": 9, "count": 2}]],
}


@pytest.fixture(scope="module")
def us_system():
    return COUNTRIES.get("us").tax_benefit_system


@pytest.mark.parametrize(
    ("text", "number"),
    [
        ("1200", 1200),
        (" 12.5 ", 12.5),
        ("-3", -3),
        (".5", 0.5),
        ("1e3", 1000.0),
        ("Infinity", math.inf),
        ("12." + "0" * 97, 12.0),
    ],
)
def test__parse_number_text__reads_one_written_number(text, number):
    assert parse_number_text(text) == number


@pytest.mark.parametrize(
    "text",
    ["", " ", "abc", "12 apples", "1,200", "1_000", "nan", "1e999", "1\n"]
    + ["1" * 101, "\u0661"],
)
def test__parse_number_text__refuses_other_text(text):
    assert parse_number_text(text) is None


def test__read_number_inputs__replaces_number_text_only(us_system):
    given = copy.deepcopy(HOUSEHOLD)

    result = read_number_inputs(given, us_system)

    expected = copy.deepcopy(HOUSEHOLD)
    expected["people"]["abc"]["employment_income"]["2026"] = 1200
    assert result == expected
    assert given == HOUSEHOLD


@pytest.mark.parametrize(
    "household",
    [
        {"people": {"you": {"age": {"2026": "abc"}}}},
        {"people": {"you": {"age": {"2025": 1, "2026": "abc"}}}},
        {"people": {"you": {"age": "abc"}}},
        {"people": {"you": {"age": {"2026": ["abc"]}}}},
        {"people": {"you": {"unknown": {"2026": "abc"}}}},
        {"people": {"state_name": {"age": {"2026": "abc"}}}},
        {"people": "abc"},
        {"person": {"age": {"2026": "abc"}}},
        {"age": {"2026": "abc"}},
        {"age": "abc"},
    ],
)
def test__read_number_inputs__refuses_text_wherever_it_is(
    household, us_system
):
    with pytest.raises(NumberInputError, match="must be a number") as error:
        read_number_inputs(household, us_system)
    assert "abc" not in str(error.value)


@pytest.mark.parametrize("country_id", ["us", "uk"])
def test__calculate__gives_the_model_numbers(country_id, monkeypatch):
    country = COUNTRIES.get(country_id)
    received = []

    class ReachedTheModel(Exception):
        pass

    def build(household, reform):
        received.append(household)
        raise ReachedTheModel

    monkeypatch.setattr(country, "_build_simulation", build)

    with pytest.raises(ReachedTheModel):
        country.calculate({"people": {"you": {"age": {"2026": "40"}}}})
    assert received[0]["people"]["you"]["age"] == {"2026": 40}

    with pytest.raises(NumberInputError):
        country.calculate({"people": {"you": {"age": {"2026": "abc"}}}})
    assert len(received) == 1


def test__calculate__checks_an_annual_value_its_months_replace(monkeypatch):
    country = COUNTRIES.get("us")
    monkeypatch.setattr(
        country, "_build_simulation", lambda *_: pytest.fail("not checked")
    )
    values = {f"2026-{month:02d}": 100 for month in range(1, 13)}
    household = {
        "spm_units": {
            "unit": {"members": [], "snap": values | {"2026": "abc"}}
        }
    }

    with pytest.raises(NumberInputError, match="spm_units/unit/snap/2026"):
        country.calculate(household)


@pytest.mark.parametrize(
    "value", ["person", "Earnings ($)", "3", 3, None, ["abc"], {"a": "abc"}]
)
def test__an_axis_field_the_engine_does_not_read__is_left_alone(
    value, us_system
):
    axis = {"name": "employment_income", "min": 0, "max": 9, "count": 2}
    household = {"axes": [[axis | {"target": value}]]}
    given = copy.deepcopy(household)

    assert read_number_inputs(household, us_system) == given
    assert household == given


def test__an_axis_with_an_unread_field__gives_the_same_results():
    country = COUNTRIES["us"]
    axis = {
        "name": "employment_income",
        "period": "2026",
        "min": 0,
        "max": 50_000,
        "count": 3,
    }
    household = {
        "people": {"you": {"age": {"2026": 40}}},
        "tax_units": {
            "unit": {"members": ["you"], "income_tax": {"2026": None}}
        },
    }

    plain, extra = (
        country.calculate(copy.deepcopy(household) | {"axes": [[given]]})
        for given in (axis, axis | {"target": "person"})
    )

    assert len(plain["tax_units"]["unit"]["income_tax"]["2026"]) == 3
    assert extra["tax_units"] == plain["tax_units"]


@pytest.mark.parametrize("field", ["min", "max", "count", "index"])
def test__text_in_an_axis_number_field__must_write_a_number(field, us_system):
    axis = {
        "name": "employment_income",
        "period": "2026",
        "min": 0,
        "max": 9,
        "count": 2,
    }

    result = read_number_inputs({"axes": [[axis | {field: "3"}]]}, us_system)

    assert result == {"axes": [[axis | {field: 3}]]}
    for refused in ("abc", ["abc"], {"2026": "abc"}):
        with pytest.raises(NumberInputError) as error:
            read_number_inputs(
                {"axes": [[axis | {field: refused}]]}, us_system
            )
        assert "abc" not in str(error.value)
