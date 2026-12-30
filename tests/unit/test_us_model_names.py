"""Check the old names and the pregnancy warning against the pinned US model.

The lists in the API name variables, places and months of the model. A model
update that changes one of them fails here, so that the list is changed too.
"""

import copy

import pytest
from policyengine_core.parameters import get_parameter

from policyengine_household_api.country import COUNTRIES
from policyengine_household_api.utils.pregnancy_warnings import (
    PREGNANCY_RULES,
    detect_pregnancy_warnings,
)
from policyengine_household_common.deprecated_inputs import (
    REPLACED_VARIABLES,
    drop_deprecated_inputs,
    replaced_variable,
    restore_old_names,
)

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


def calculate_with_old_names(household, country):
    filtered = drop_deprecated_inputs(household, country.tax_benefit_system)
    result = country.calculate(filtered.household)
    return restore_old_names(result, filtered.old_names), filtered.warnings


class TestOldNames:
    @pytest.mark.parametrize("name, entry", REPLACED_VARIABLES.items())
    def test__entry_applies_to_the_pinned_model(self, us, name, entry):
        system = us.tax_benefit_system

        assert replaced_variable(name, entry.place, system) is entry

    def test__renamed_entry__counts_like_the_new_name(self, us):
        def tax_with(name):
            household = household_of(
                {"ann": {"employment_income": {"2026": 40_000}}},
                "LA",
                tax_units={
                    name: {"2026": 100},
                    "la_income_tax": {"2026": None},
                },
            )
            result, _ = calculate_with_old_names(household, us)
            return result["tax_units"]["unit of ann"]["la_income_tax"]["2026"]

        assert tax_with(REFUNDABLE_OLD) == tax_with(REFUNDABLE_NEW)
        assert tax_with(REFUNDABLE_OLD) == pytest.approx(
            tax_with("la_school_readiness_credit") - 100, abs=0.01
        )

    def test__alameda__unit_passes_only_if_everybody_does(self, us):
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

    def test__denver__unit_qualifies_if_anybody_does(self, us):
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


STATES = "gov.states"
MONTHS_IN_THE_MODEL = [
    ("DE", f"{STATES}.de.dhss.tanf.eligibility.pregnancy_month", "month {}"),
    ("FL", f"{STATES}.fl.dcf.tanf.eligibility.pregnancy_month", "month {}"),
    (
        "FL",
        f"{STATES}.fl.dcf.tanf.eligibility"
        ".pregnancy_month_with_work_restriction",
        "month {}",
    ),
    ("HI", f"{STATES}.hi.dhs.tanf.eligibility.pregnancy_month", "month {}"),
    (
        "ID",
        f"{STATES}.id.tafi.eligibility.third_trimester_start_month",
        "month {}",
    ),
    (
        "LA",
        f"{STATES}.la.dcfs.fitap.eligibility.minimum_pregnancy_month",
        "month {}",
    ),
    ("ME", f"{STATES}.me.dhhs.tanf.pregnancy_due_date_days", "{} days"),
    ("ME", f"{STATES}.me.dhhs.tanf.pregnancy_month.min", "month {}"),
    (
        "NE",
        f"{STATES}.ne.dhhs.adc.eligibility.first_pregnancy_month",
        "month {}",
    ),
    (
        "NM",
        f"{STATES}.nm.hca.nm_works.eligibility.minimum_pregnancy_month",
        "month {}",
    ),
    (
        "WI",
        f"{STATES}.wi.dcf.works.placement.arp_pregnancy_month_threshold",
        "month {}",
    ),
]


class TestPregnancyRules:
    @pytest.mark.parametrize("state, path, words", MONTHS_IN_THE_MODEL)
    def test__month_in_the_text__is_the_parameter(
        self, us, state, path, words
    ):
        parameter = get_parameter(us.tax_benefit_system.parameters, path)
        rule = PREGNANCY_RULES[state][-1]

        assert words.format(int(parameter("2027-01-01"))) in rule.pays

    @pytest.mark.parametrize(
        "path",
        [
            f"{STATES}.ut.dwf.fep.eligibility.months_before_due_month",
            f"{STATES}.id.tafi.eligibility.pregnancy_months_before_due",
        ],
    )
    def test__three_months_before__is_the_parameter(self, us, path):
        parameter = get_parameter(us.tax_benefit_system.parameters, path)

        assert parameter("2025-01-01") == 3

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

        assert len(pregnancy_warnings(without, us)) == 1
        assert us.calculate(without)["spm_units"]["home"]["tanf"] == {
            "2026": 0
        }
        assert pregnancy_warnings(with_entries, us) == []
        aid = us.calculate(with_entries)["spm_units"]["home"]["tanf"]["2026"]
        assert aid > 0
