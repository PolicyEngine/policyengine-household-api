"""Unit tests for the warning about a pregnancy without its month."""

import copy
import re

import pytest

from policyengine_household_api.utils.pregnancy_warnings import (
    PREGNANCY_RULES,
    detect_pregnancy_warnings,
)
from tests.fixtures.us_models import (
    NEW_VERSION,
    OLD_VERSION,
    fake_system,
    new_us_model,
    old_us_model,
)

MONTH = "current_pregnancy_month"
MONTH_STATES = ["DE", "FL", "HI", "ID", "LA", "ME", "NE", "NM", "WI"]


def pregnant_in(state=None, year="2026", name="state_name", **entries):
    """Return a household of one pregnant person, ``you``, in a state."""
    home = {"members": ["you"]}
    if state is not None:
        home[name] = {year: state}
    return {
        "people": {
            "you": {
                "age": {year: 28},
                "is_pregnant": {year: True},
                **entries,
            }
        },
        "households": {"home": home},
    }


def warnings_for(
    household, system=new_us_model, version=NEW_VERSION, country_id="us"
):
    original = copy.deepcopy(household)
    warnings = detect_pregnancy_warnings(
        household, system, country_id, version
    )
    assert household == original
    return warnings


def messages_for(household, **kwargs):
    return [warning.message for warning in warnings_for(household, **kwargs)]


def text(state, entries="`current_pregnancy_month`", year="2026", more=""):
    """Return the message for the person ``you`` in one year."""
    return (
        f"`is_pregnant` on `people/you` came without {entries} for {year}. "
        f"In {state}, cash aid for a pregnancy alone depends on the month of "
        f"the pregnancy. Send {entries} with a key for each month, such as "
        f"`{year}-08`.{more}"
    )


@pytest.mark.parametrize(
    "state, expected",
    [
        ("DE", text("Delaware")),
        (
            "FL",
            text(
                "Florida",
                more=" The rule also reads "
                "`fl_tca_has_verified_pregnancy_work_restriction`.",
            ),
        ),
        ("HI", text("Hawaii")),
        ("LA", text("Louisiana")),
        (
            "ME",
            text(
                "Maine",
                "`current_pregnancy_month` or "
                "`me_tanf_expected_delivery_date`",
            ),
        ),
        ("NE", text("Nebraska")),
        (
            "NM",
            text(
                "New Mexico",
                more=" The rule also reads "
                "`nm_works_pregnancy_medically_verified` and "
                "`nm_works_unborn_child_eligible`.",
            ),
        ),
        ("UT", text("Utah", "`ut_fep_verified_due_date`")),
        (
            "WI",
            text(
                "Wisconsin",
                more=" The rule also reads "
                "`wi_works_verified_at_risk_pregnancy`.",
            ),
        ),
    ],
)
def test__each_state__names_its_entries(state, expected):
    assert messages_for(pregnant_in(state)) == [expected]


@pytest.mark.parametrize(
    "year, expected",
    [
        (
            "2025",
            text(
                "Idaho",
                "`id_tafi_months_until_due`",
                "2025",
                " The rule also reads `id_tafi_medically_unable_to_work`.",
            ),
        ),
        (
            "2026",
            text(
                "Idaho",
                more=" The rule also reads "
                "`id_tafi_medically_unable_to_work` and "
                "`id_tafi_months_until_due`. Before July 2026 the last of "
                "these counts instead of the month.",
            ),
        ),
        (
            "2027",
            text(
                "Idaho",
                year="2027",
                more=" The rule also reads "
                "`id_tafi_medically_unable_to_work`.",
            ),
        ),
    ],
)
def test__idaho__names_the_entry_of_the_year(year, expected):
    assert messages_for(pregnant_in("ID", year=year)) == [expected]


@pytest.mark.parametrize("state", PREGNANCY_RULES)
def test__text__claims_no_month_and_no_result(state):
    # A reform or a later model can change the first month, and other rules
    # can bring the aid.
    [message] = messages_for(pregnant_in(state))

    numbers = re.findall(r"\d+", message.replace("2026-08", ""))
    assert set(numbers) == {"2026"}
    assert "includes" not in message


def test__new_mexico__has_no_rule_before_2024():
    assert len(messages_for(pregnant_in("NM", year="2024"))) == 1
    assert messages_for(pregnant_in("NM", year="2023")) == []


@pytest.mark.parametrize("state", MONTH_STATES)
def test__month_was_sent__no_warning(state):
    household = pregnant_in(state, **{MONTH: {"2026-08": 7}})

    assert warnings_for(household) == []


def test__due_date_was_sent__no_warning_in_utah_or_maine():
    for state, name in [
        ("UT", "ut_fep_verified_due_date"),
        ("ME", "me_tanf_expected_delivery_date"),
    ]:
        due_date = {name: {"2026": "2026-08-15"}}
        assert warnings_for(pregnant_in(state, **due_date)) == []


def test__month_alone__does_not_help_in_utah():
    household = pregnant_in("UT", **{MONTH: {"2026-08": 7}})

    assert len(warnings_for(household)) == 1


def test__null_month__counts_as_missing():
    household = pregnant_in("HI", **{MONTH: {"2026-08": None}})

    assert len(warnings_for(household)) == 1


@pytest.mark.parametrize("month", ["2025-12", "2027-01"])
def test__month_for_another_year__counts_as_missing(month):
    household = pregnant_in("HI", **{MONTH: {month: 5}})

    assert len(warnings_for(household)) == 1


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
    household["people"]["ann"] = {}
    household["axes"] = [
        [{"name": MONTH, "min": 1, "max": 9, "count": 9} | axis]
    ]

    assert len(warnings_for(household)) == count


def test__axis_for_the_second_person__leaves_the_first_one():
    household = pregnant_in("HI")
    household["people"]["ann"] = {"is_pregnant": {"2026": True}}
    household["households"]["home"]["members"].append("ann")
    household["axes"] = [
        [
            {
                "name": MONTH,
                "period": "2026-05",
                "index": 1,
                "min": 1,
                "max": 9,
                "count": 9,
            }
        ]
    ]

    assert [w.person for w in warnings_for(household)] == ["you"]


def test__two_people__only_the_one_without_a_month_is_named():
    household = pregnant_in("HI", **{MONTH: {"2026-08": 9}})
    household["people"]["ann"] = {"is_pregnant": {"2026": True}}
    household["households"]["home"]["members"].append("ann")

    [warning] = warnings_for(household)

    assert warning.person == "ann"
    assert "on `people/ann` came without" in warning.message


def test__several_years__share_one_warning():
    household = pregnant_in("HI")
    household["people"]["you"]["is_pregnant"] = {
        "2027": True,
        "2026": True,
        "2025": False,
    }
    household["households"]["home"]["state_name"] = {
        "2025": "HI",
        "2026": "HI",
        "2027": "HI",
    }

    [message] = messages_for(household)

    assert "`current_pregnancy_month` for 2026 and 2027." in message
    assert "such as `2026-08`." in message


def test__person_moves__only_the_year_in_the_state_counts():
    household = pregnant_in()
    household["people"]["you"]["is_pregnant"] = {"2026": True, "2027": True}
    household["households"]["home"]["state_name"] = {
        "2026": "HI",
        "2027": "TX",
    }

    [message] = messages_for(household)

    assert "for 2026." in message


@pytest.mark.parametrize("value", [False, None, 0, "false"])
def test__not_pregnant__no_warning(value):
    household = pregnant_in("HI")
    household["people"]["you"]["is_pregnant"] = {"2026": value}

    assert warnings_for(household) == []


@pytest.mark.parametrize("state", ["ND", "MT", "NV", "TX", "CA", "nowhere"])
def test__state_without_a_rule__no_warning(state):
    assert warnings_for(pregnant_in(state)) == []


def test__household_without_a_state__no_warning():
    assert warnings_for(pregnant_in()) == []


def test__person_without_a_household__no_warning():
    household = pregnant_in("HI")
    household["households"]["home"]["members"] = []
    assert warnings_for(household) == []

    del household["households"]
    assert warnings_for(household) == []


@pytest.mark.parametrize(
    "name, value",
    [
        ("state_name", "HI"),
        ("state_code", "HI"),
        ("state_code_str", "HI"),
        ("state_fips", 15),
        ("state_fips", "15"),
    ],
)
def test__state_in_any_form__is_read(name, value):
    [warning] = warnings_for(pregnant_in(value, name=name))

    assert warning.rule.state == "Hawaii"


def test__state_code_wins_over_state_name():
    household = pregnant_in("HI")
    household["households"]["home"]["state_code"] = {"2026": "TX"}

    assert warnings_for(household) == []


class TestModelVersion:
    """The older model read ``is_pregnant`` alone in some states."""

    @pytest.mark.parametrize("state", PREGNANCY_RULES)
    @pytest.mark.parametrize(
        "version", [OLD_VERSION, "2.299.3", "2.30.0", "1.999.9"]
    )
    def test__before_the_rules__no_warning(self, state, version):
        # Give the older version every name, so that only the number decides.
        household = pregnant_in(state)

        assert warnings_for(household, version=version) == []
        assert (
            warnings_for(household, system=old_us_model, version=version) == []
        )

    @pytest.mark.parametrize("state", PREGNANCY_RULES)
    @pytest.mark.parametrize(
        "version", [NEW_VERSION, "2.299.11", "2.1000.0", "3.0.0", "10.0.0"]
    )
    def test__from_the_rules_on__one_warning(self, state, version):
        assert len(warnings_for(pregnant_in(state), version=version)) == 1

    @pytest.mark.parametrize("version", [None, "", "latest"])
    def test__unknown_version__no_warning(self, version):
        assert warnings_for(pregnant_in("HI"), version=version) == []


def test__model_without_the_entry__no_warning():
    system = fake_system({"is_pregnant": "people"})

    for state in PREGNANCY_RULES:
        assert warnings_for(pregnant_in(state), system=system) == []


def test__other_country__no_warning():
    assert warnings_for(pregnant_in("HI"), country_id="uk") == []
