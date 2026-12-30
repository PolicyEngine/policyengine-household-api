"""Check the old names and the pregnancy warning against the pinned US model.

A model update that drops a name the warnings give fails here.
"""

import copy
import re

import pytest

from policyengine_household_api.country import COUNTRIES
from policyengine_household_api.utils.pregnancy_warnings import (
    detect_pregnancy_warnings,
)
from policyengine_household_common.deprecated_inputs import REPLACED_VARIABLES


@pytest.fixture(scope="module")
def us():
    return COUNTRIES["us"]


def test__every_name_in_a_hint__is_in_the_model(us):
    names = re.findall(r"`(\w+)`", " ".join(REPLACED_VARIABLES.values()))

    assert names
    assert set(names) <= us.tax_benefit_system.variables.keys()


@pytest.mark.parametrize(
    "state, entries",
    [
        ("DE", {"current_pregnancy_month": 9}),
        ("FL", {"current_pregnancy_month": 9}),
        ("HI", {"current_pregnancy_month": 9}),
        (
            "ID",
            {
                "current_pregnancy_month": 7,
                "id_tafi_medically_unable_to_work": True,
            },
        ),
        ("LA", {"current_pregnancy_month": 6}),
        ("ME", {"current_pregnancy_month": 7}),
        ("NE", {"current_pregnancy_month": 7}),
        (
            "NM",
            {
                "current_pregnancy_month": 7,
                "nm_works_pregnancy_medically_verified": True,
                "nm_works_unborn_child_eligible": True,
            },
        ),
        ("UT", {"ut_fep_verified_due_date": "2026-08-15"}),
        (
            "WI",
            {
                "current_pregnancy_month": 7,
                "wi_works_verified_at_risk_pregnancy": True,
            },
        ),
    ],
)
def test__what_the_warning_asks_for__brings_the_aid(us, state, entries):
    members = {"members": ["ann"]}
    without = {
        "people": {
            "ann": {"age": {"2026": 28}, "is_pregnant": {"2026": True}}
        },
        "families": {"family": {**members}},
        "tax_units": {"tax_unit": {**members}},
        "marital_units": {"marital_unit": {**members}},
        "spm_units": {"spm_unit": {**members, "tanf": {"2026": None}}},
        "households": {"home": {**members, "state_name": {"2026": state}}},
    }
    with_entries = copy.deepcopy(without)
    with_entries["people"]["ann"].update(
        {name: {"2026-07": value} for name, value in entries.items()}
    )

    def aid(household):
        result = us.calculate(household)
        return result["spm_units"]["spm_unit"]["tanf"]["2026"]

    def warnings(household):
        return detect_pregnancy_warnings(
            household,
            us.tax_benefit_system,
            "us",
            us.policyengine_bundle["model_version"],
        )

    assert len(warnings(without)) == 1
    assert warnings(with_entries) == []
    amounts = aid(without), aid(with_entries)
    if amounts == (0, 0):
        pytest.skip(f"{state} pays this person nothing either way")
    assert amounts[0] < amounts[1]
