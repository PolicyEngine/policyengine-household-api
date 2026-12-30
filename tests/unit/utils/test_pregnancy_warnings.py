"""Unit tests for the warning about a pregnancy without its month."""

import copy
from types import SimpleNamespace

import pytest

from policyengine_household_api.utils.pregnancy_warnings import (
    PREGNANCY_RULES,
    detect_pregnancy_warnings,
)

MONTH = "current_pregnancy_month"
DUE_IN = "id_tafi_months_until_due"
UNABLE = "id_tafi_medically_unable_to_work"
MODEL = SimpleNamespace(
    variables={
        name
        for rule in PREGNANCY_RULES
        for name in rule.entries + rule.also_reads
    }
)


def pregnant_in(state, year="2026", name="state_name", **entries):
    """Return a household of one pregnant person, ``you``, in a state."""
    return {
        "people": {"you": {"is_pregnant": {year: True}, **entries}},
        "households": {"home": {"members": ["you"], name: {year: state}}},
    }


def warnings_for(
    household, system=MODEL, country_id="us", model_version="2.299.4"
):
    original = copy.deepcopy(household)
    warnings = detect_pregnancy_warnings(
        household, system, country_id, model_version
    )
    assert household == original
    return warnings


@pytest.mark.parametrize(
    "code, year, state, entries, more",
    [
        ("DE", 2026, "Delaware", [MONTH], ""),
        (
            "FL",
            2026,
            "Florida",
            [MONTH],
            " The rule also reads "
            "`fl_tca_has_verified_pregnancy_work_restriction`.",
        ),
        ("HI", 2026, "Hawaii", [MONTH], ""),
        ("ID", 2025, "Idaho", [DUE_IN], f" The rule also reads `{UNABLE}`."),
        (
            "ID",
            2026,
            "Idaho",
            [MONTH],
            f" Before July 2026, `{DUE_IN}` counts instead. The rule also "
            f"reads `{UNABLE}`.",
        ),
        ("LA", 2026, "Louisiana", [MONTH], ""),
        ("ME", 2026, "Maine", [MONTH, "me_tanf_expected_delivery_date"], ""),
        ("NE", 2026, "Nebraska", [MONTH], ""),
        (
            "NM",
            2026,
            "New Mexico",
            [MONTH],
            " The rule also reads `nm_works_pregnancy_medically_verified` and "
            "`nm_works_unborn_child_eligible`.",
        ),
        ("UT", 2026, "Utah", ["ut_fep_verified_due_date"], ""),
        (
            "WI",
            2026,
            "Wisconsin",
            [MONTH],
            " The rule also reads `wi_works_verified_at_risk_pregnancy`.",
        ),
    ],
)
def test__each_state__names_its_entries(code, year, state, entries, more):
    names = " or ".join(f"`{name}`" for name in entries)

    assert warnings_for(pregnant_in(code, str(year))) == [
        f"`is_pregnant` on `people/you` came without {names} for {year}. In "
        f"{state}, cash aid for a pregnancy alone depends on the month of the "
        f"pregnancy. Send {names} with a key for each month, such as "
        f"`{year}-08`.{more}"
    ]
    for name in entries:
        given = pregnant_in(code, str(year), **{name: {f"{year}-08": 7}})
        assert warnings_for(given) == []


@pytest.mark.parametrize(
    "state, year",
    [("NM", "2023"), ("NE", "2015"), ("ID", "2021"), ("ND", "2026"), ("", "")],
)
def test__no_rule__no_warning(state, year):
    assert warnings_for(pregnant_in(state, year or "2026")) == []


@pytest.mark.parametrize("period", ["2025-12", "2027-01"])
def test__month_for_another_year__counts_as_missing(period):
    assert len(warnings_for(pregnant_in("HI", **{MONTH: {period: 5}}))) == 1


def test__null_month__counts_as_missing():
    null = {MONTH: {"2026-08": None}}

    assert len(warnings_for(pregnant_in("HI", **null))) == 1


@pytest.mark.parametrize(
    "axis, count",
    [
        ({"period": "2026-05"}, 0),
        ({"period": "2026-05", "index": 0}, 0),
        ({"period": "2027-04"}, 1),
        ({"period": "2026-05", "index": 1}, 1),
        ({"period": "2026-05", "name": "age"}, 1),
        ({}, 1),
    ],
)
def test__axis__counts_for_its_own_person_and_year(axis, count):
    household = pregnant_in("HI")
    household["axes"] = [[{"name": MONTH, "count": 9} | axis]]

    assert len(warnings_for(household)) == count


def test__two_people__only_the_one_without_a_month_is_named():
    household = pregnant_in("HI", **{MONTH: {"2026-08": 9}})
    household["people"]["ann"] = {"is_pregnant": {"2026": True}}
    household["households"]["home"]["members"].append("ann")

    [warning] = warnings_for(household)

    assert "on `people/ann` came without" in warning


@pytest.mark.parametrize(
    "states, expected",
    [
        ("HI HI HI", [f"`{MONTH}` for 2025, 2026, 2027. In Hawaii"]),
        (
            "ID ID ID",
            [
                f"`{DUE_IN}` for 2025. In Idaho",
                f"`{MONTH}` for 2026, 2027. In Idaho",
            ],
        ),
        (
            "UT HI ND",
            [
                "`ut_fep_verified_due_date` for 2025. In Utah",
                f"`{MONTH}` for 2026. In Hawaii",
            ],
        ),
    ],
)
def test__several_years__one_warning_for_each_rule(states, expected):
    household = pregnant_in("HI")
    years = ["2025", "2026", "2027"]
    household["people"]["you"]["is_pregnant"] = dict.fromkeys(years, True)
    household["households"]["home"]["state_name"] = dict(
        zip(years, states.split())
    )

    warnings = warnings_for(household)

    assert len(warnings) == len(expected)
    for warning, text in zip(warnings, expected):
        assert f"without {text}" in warning


def test__idaho_in_2026__either_entry_counts():
    assert warnings_for(pregnant_in("ID", **{DUE_IN: {"2026-03": 1}})) == []


@pytest.mark.parametrize("year", ["2027", "2028"])
def test__idaho_after_2026__the_earlier_entry_no_longer_counts(year):
    entered = pregnant_in("ID", year, **{DUE_IN: {f"{year}-03": 1}})
    on_axis = pregnant_in("ID", year)
    on_axis["axes"] = [[{"name": DUE_IN, "period": f"{year}-03", "count": 2}]]

    for household in (entered, on_axis):
        [warning] = warnings_for(household)
        assert f"came without `{MONTH}` for {year}. In Idaho" in warning


@pytest.mark.parametrize("value", [False, None, 0, "false"])
def test__not_pregnant__no_warning(value):
    household = pregnant_in("HI")
    household["people"]["you"]["is_pregnant"] = {"2026": value}

    assert warnings_for(household) == []


@pytest.mark.parametrize(
    "households",
    [
        None,
        {"home": {"members": ["you"]}},
        {"home": {"members": ["you"], "state_name": {"2025": "HI"}}},
        {
            "home": {"members": ["you"]},
            "another home": {
                "members": ["ann"],
                "state_name": {"2026": "HI"},
            },
        },
    ],
)
def test__person_without_a_state__no_warning(households):
    household = {**pregnant_in("HI"), "households": households}

    assert warnings_for(household) == []


@pytest.mark.parametrize("members", [{}, {"members": ["ann"]}])
def test__only_household__is_everyones_home(members):
    household = pregnant_in("HI")
    household["households"] = {
        "home": {"state_name": {"2026": "HI"}, **members}
    }

    assert len(warnings_for(household)) == 1


@pytest.mark.parametrize(
    "name, value",
    [("state_code", "HI"), ("state_code_str", "HI"), ("state_fips", 15)],
)
def test__state_in_any_form__is_read(name, value):
    assert len(warnings_for(pregnant_in(value, name=name))) == 1


def test__text_that_is_no_state_code__no_warning():
    assert warnings_for(pregnant_in("0HI", name="state_code")) == []


@pytest.mark.parametrize(
    "version, count",
    [("2.239.23", 0), ("2.299.3", 0), ("2.30.0", 0), (None, 0), ("", 0)]
    + [("2.299.4", 1), ("2.299.11", 1), ("2.1000.0", 1), ("3.0.0", 1)],
)
def test__model_version__decides(version, count):
    assert len(warnings_for(pregnant_in("HI"), model_version=version)) == count


def test__other_country_or_model_without_the_entry__no_warning():
    household = pregnant_in("HI")

    assert warnings_for(household, country_id="uk") == []
    assert warnings_for(household, SimpleNamespace(variables=set())) == []
