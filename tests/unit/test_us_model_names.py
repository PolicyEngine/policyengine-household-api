"""Check the old names and the pregnancy warning against the pinned US model.

The lists in the API name variables of the model and their places. A model
update that drops one of them fails here, so that the list is changed too. An
old name that a later model has again passes through, and its tests skip.
"""

import copy

import pytest

from policyengine_household_api.country import COUNTRIES
from policyengine_household_api.utils.pregnancy_warnings import (
    detect_pregnancy_warnings,
)
from policyengine_household_common.deprecated_inputs import (
    REPLACED_VARIABLES,
    drop_deprecated_inputs,
    replaced_variable,
    restore_old_names,
)
from tests.fixtures.us_models import is_replaced

ALAMEDA = "ca_ala_general_assistance_personal_property_eligible"
DENVER_OLD = "has_co_denver_dhs_elderly_disabled"
DENVER_NEW = "is_co_denver_dhs_elderly_disabled"
REFUNDABLE_OLD = "la_school_readiness_credit_refundable"
REFUNDABLE_NEW = "la_refundable_school_readiness_credit"


@pytest.fixture(scope="module")
def us():
    return COUNTRIES["us"]


def pregnancy_warnings(household, country):
    return detect_pregnancy_warnings(
        household,
        country.tax_benefit_system,
        "us",
        country.policyengine_bundle["model_version"],
    )


def household_of(people, state, **groups):
    """Return a 2026 household of unmarried people who share every unit."""
    names = list(people)
    household = {
        "people": {
            name: {"age": {"2026": 28}, **entries}
            for name, entries in people.items()
        },
        "families": {"home": {"members": names}},
        "tax_units": {
            f"unit of {name}": {"members": [name]} for name in names
        },
        "marital_units": {
            f"unit of {name}": {"members": [name]} for name in names
        },
        "spm_units": {"home": {"members": names}},
        "households": {
            "home": {"members": names, "state_name": {"2026": state}}
        },
    }
    for plural, variables in groups.items():
        next(iter(household[plural].values())).update(variables)
    return household


def skip_unless_replaced(name, country):
    if not is_replaced(name, country.tax_benefit_system):
        pytest.skip(f"the model has {name} again")


def calculate_with_old_names(household, country):
    filtered = drop_deprecated_inputs(household, country.tax_benefit_system)
    result = country.calculate(filtered.household)
    return restore_old_names(result, filtered.old_names), filtered.warnings


class TestOldNames:
    @pytest.mark.parametrize("name, entry", REPLACED_VARIABLES.items())
    def test__old_name__passes_through_or_has_a_successor(
        self, us, name, entry
    ):
        system = us.tax_benefit_system
        household = household_of({"ann": {}}, "CA")
        next(iter(household[entry.place].values()))[name] = {"2026": None}

        result = drop_deprecated_inputs(household, system)

        if is_replaced(name, system):
            assert replaced_variable(name, entry.place, system) is entry
            assert len(result.warnings) == 1
        else:
            assert result.household == household
            assert result.warnings == []

    def test__renamed_entry__counts_like_the_new_name(self, us):
        skip_unless_replaced(REFUNDABLE_OLD, us)

        def tax_with(**credits):
            household = household_of(
                {"ann": {"employment_income": {"2026": 40_000}}},
                "LA",
                tax_units={**credits, "la_income_tax": {"2026": None}},
            )
            result, _ = calculate_with_old_names(household, us)
            return result["tax_units"]["unit of ann"]["la_income_tax"]["2026"]

        with_old_name = tax_with(**{REFUNDABLE_OLD: {"2026": 100}})
        with_both_names = tax_with(
            **{REFUNDABLE_OLD: {"2026": 100}, REFUNDABLE_NEW: {"2025": None}}
        )

        assert with_old_name == tax_with(**{REFUNDABLE_NEW: {"2026": 100}})
        assert with_old_name == with_both_names
        assert with_old_name == pytest.approx(tax_with() - 100, abs=0.01)

    def test__alameda__unit_passes_only_if_everybody_does(self, us):
        skip_unless_replaced(ALAMEDA, us)

        def results(ann_property):
            household = household_of(
                {
                    "ann": {"personal_property": {"2026": ann_property}},
                    "bo": {"personal_property": {"2026": 0}},
                },
                "CA",
                households={"county_fips": {"2026": "06001"}},
                spm_units={ALAMEDA: {"2026-03": None}},
            )
            result, _ = calculate_with_old_names(household, us)
            people = result["people"]
            return (
                people["ann"][ALAMEDA]["2026-03"],
                people["bo"][ALAMEDA]["2026-03"],
                result["spm_units"]["home"][ALAMEDA]["2026-03"],
            )

        assert results(0) == (True, True, True)
        assert results(50_000) == (False, True, False)

    @pytest.mark.parametrize("last_month, answer", [(11, True), (12, False)])
    def test__alameda__a_year_is_december(self, us, last_month, answer):
        skip_unless_replaced(ALAMEDA, us)
        household = household_of(
            {
                "ann": {ALAMEDA: {"2026": True, "2026-01": False}},
                "bo": {ALAMEDA: {"2026": True, f"2026-{last_month}": False}},
            },
            "CA",
            spm_units={ALAMEDA: {"2026": None, "2026-12": None}},
        )

        result, _ = calculate_with_old_names(household, us)

        assert result["spm_units"]["home"][ALAMEDA] == {
            "2026": answer,
            "2026-12": answer,
        }

    def test__denver__unit_qualifies_if_anybody_does(self, us):
        skip_unless_replaced(DENVER_OLD, us)
        household = household_of(
            {"ann": {"is_disabled": {"2026": True}}, "bo": {}},
            "CO",
            spm_units={DENVER_OLD: {"2026": None}},
        )

        result, _ = calculate_with_old_names(household, us)

        assert result["people"]["ann"][DENVER_NEW] == {"2026": True}
        assert result["people"]["bo"][DENVER_NEW] == {"2026": False}
        assert result["spm_units"]["home"][DENVER_OLD] == {"2026": True}

    def test__results_along_an_axis__stand_under_the_old_name(self, us):
        skip_unless_replaced(DENVER_OLD, us)
        household = household_of(
            {"ann": {}, "bo": {}},
            "CO",
            spm_units={DENVER_OLD: {"2026": None}},
        )
        del household["people"]["ann"]["age"]
        household["axes"] = [
            [
                {
                    "name": "age",
                    "period": "2026",
                    "min": 20,
                    "max": 80,
                    "count": 2,
                }
            ]
        ]

        result, _ = calculate_with_old_names(household, us)

        assert result["people"]["ann"][DENVER_NEW] == {"2026": [0.0, 1.0]}
        assert result["spm_units"]["home"][DENVER_OLD] == {"2026": [0.0, 1.0]}


class TestPregnancyRules:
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
    def test__what_the_warning_asks_for__brings_the_aid(
        self, us, state, entries
    ):
        without = household_of(
            {"ann": {"is_pregnant": {"2026": True}}},
            state,
            spm_units={"tanf": {"2026": None}},
        )
        with_entries = copy.deepcopy(without)
        with_entries["people"]["ann"].update(
            {name: {"2026-07": value} for name, value in entries.items()}
        )

        def aid(household):
            result = us.calculate(household)
            return result["spm_units"]["home"]["tanf"]["2026"]

        assert len(pregnancy_warnings(without, us)) == 1
        assert pregnancy_warnings(with_entries, us) == []
        assert aid(with_entries) > aid(without)
