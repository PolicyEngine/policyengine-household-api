"""Unit tests for the warning about a pregnancy without its month."""

import copy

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


@pytest.mark.parametrize(
    "state, name, first_month",
    [
        ("DE", "Delaware", 9),
        ("HI", "Hawaii", 9),
        ("LA", "Louisiana", 6),
        ("NE", "Nebraska", 7),
    ],
)
def test__state_that_reads_only_the_month(state, name, first_month):
    assert messages_for(pregnant_in(state)) == [
        "`is_pregnant` on `people/you` came without "
        f"`current_pregnancy_month` for 2026. {name} pays cash aid for a "
        f"pregnancy alone from month {first_month}, so this calculation "
        "includes none. Send `current_pregnancy_month` for each month, as in "
        f'`{{"2026-05": {first_month}}}`.'
    ]


def test__florida__names_the_work_restriction():
    assert messages_for(pregnant_in("FL")) == [
        "`is_pregnant` on `people/you` came without "
        "`current_pregnancy_month` for 2026. Florida pays cash aid for a "
        "pregnancy alone from month 9, or from month 7 if a doctor has "
        "ordered the person not to work, so this calculation includes none. "
        "Send `current_pregnancy_month` for each month, as in "
        '`{"2026-05": 9}`. Add '
        "`fl_tca_has_verified_pregnancy_work_restriction` if there is such "
        "an order."
    ]


def test__maine__names_the_due_date():
    assert messages_for(pregnant_in("ME")) == [
        "`is_pregnant` on `people/you` came without "
        "`current_pregnancy_month` or `me_tanf_expected_delivery_date` for "
        "2026. Maine pays cash aid for a pregnancy alone in the 90 days "
        "before the due date, or from month 7 if no due date is sent, so "
        "this calculation includes none. Send `current_pregnancy_month` for "
        'each month, as in `{"2026-05": 7}`. Or send the due date as '
        "`me_tanf_expected_delivery_date`."
    ]


def test__new_mexico__names_both_further_entries():
    assert messages_for(pregnant_in("NM")) == [
        "`is_pregnant` on `people/you` came without "
        "`current_pregnancy_month` for 2026. New Mexico pays cash aid for a "
        "pregnancy alone from month 7, if the pregnancy is medically "
        "verified and the child would live with the person and qualify once "
        "born, so this calculation includes none. Send "
        "`current_pregnancy_month` for each month, as in "
        '`{"2026-05": 7}`, with `nm_works_pregnancy_medically_verified` and '
        "`nm_works_unborn_child_eligible`."
    ]


def test__wisconsin__names_the_verified_risk():
    assert messages_for(pregnant_in("WI")) == [
        "`is_pregnant` on `people/you` came without "
        "`current_pregnancy_month` for 2026. Wisconsin pays cash aid for a "
        "pregnancy alone from month 7, if a doctor has verified that the "
        "pregnancy is at risk and prevents work, so this calculation "
        "includes none. Send `current_pregnancy_month` for each month, as in "
        '`{"2026-05": 7}`, with `wi_works_verified_at_risk_pregnancy`.'
    ]


def test__utah__reads_the_due_date():
    assert messages_for(pregnant_in("UT")) == [
        "`is_pregnant` on `people/you` came without "
        "`ut_fep_verified_due_date` for 2026. Utah pays cash aid for a "
        "pregnancy alone from three months before the month of the verified "
        "due date, so this calculation includes none. Send "
        "`ut_fep_verified_due_date` for each month, as in "
        '`{"2026-05": "2026-08-15"}`.'
    ]


class TestIdaho:
    """Idaho's rule changed on July 1, 2026, and reads another entry since."""

    def test__until_2025__reads_the_months_until_the_birth(self):
        [message] = messages_for(pregnant_in("ID", year="2025"))

        assert "came without `id_tafi_months_until_due` for 2025" in message
        assert "from three months before the month of the birth" in message
        assert "includes none. Send `id_tafi_months_until_due`" in message
        assert "with `id_tafi_medically_unable_to_work`" in message

    def test__in_2026__reads_the_month_from_july(self):
        [message] = messages_for(pregnant_in("ID"))

        assert "came without `current_pregnancy_month` for 2026" in message
        assert "from month 7, if the person is medically unable" in message
        assert "includes none from July 2026 on." in message
        assert "with `id_tafi_medically_unable_to_work`" in message
        assert "before July 2026 send `id_tafi_months_until_due`" in message

    def test__from_2027__reads_only_the_month(self):
        [message] = messages_for(pregnant_in("ID", year="2027"))

        assert "came without `current_pregnancy_month` for 2027" in message
        assert "id_tafi_months_until_due" not in message


def test__new_mexico__in_2024__pays_without_the_month_until_june():
    [message] = messages_for(pregnant_in("NM", year="2024"))

    assert "includes none from July 2024 on." in message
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


def test__entry_for_another_year():
    # The model carries an entry over to later years, but never back.
    earlier = pregnant_in("HI", **{MONTH: {"2025-12": 5}})
    later = pregnant_in("HI", **{MONTH: {"2027-01": 5}})
    # Utah's due date has a formula, so it isn't carried over.
    due_date = {"ut_fep_verified_due_date": {"2025": "2026-02-01"}}

    assert warnings_for(earlier) == []
    assert len(warnings_for(later)) == 1
    assert len(warnings_for(pregnant_in("UT", **due_date))) == 1


def test__month_varied_by_an_axis__no_warning():
    household = pregnant_in("HI")
    household["axes"] = [[{"name": MONTH, "min": 1, "max": 9, "count": 9}]]

    assert warnings_for(household) == []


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
    assert '`{"2026-05": 9}`' in message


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
    """The older model paid the aid without the month in some states."""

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
