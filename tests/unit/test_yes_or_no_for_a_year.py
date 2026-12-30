"""What a yes or no by month returns for a year, on the engine itself.

The API answers for a unit whose old name now stands on each person. A small
model has that name on the unit, as policyengine-us 2.239.23 does, or on each
person, as 2.299.4 does. The unit has to get the same answer from both.
"""

import copy
from types import SimpleNamespace

import pytest
from policyengine_core.entities import build_entity
from policyengine_core.periods import MONTH
from policyengine_core.simulations import Simulation
from policyengine_core.taxbenefitsystems import TaxBenefitSystem
from policyengine_core.variables import Variable

from policyengine_household_api.country import PolicyEngineCountry
from policyengine_household_common.deprecated_inputs import (
    drop_deprecated_inputs,
    restore_old_names,
)

NAME = "ca_ala_general_assistance_personal_property_eligible"
LIMIT = 500

Person = build_entity("person", "people", "Person", is_person=True)
SPMUnit = build_entity(
    "spm_unit",
    "spm_units",
    "SPM unit",
    roles=[{"key": "member", "plural": "members", "label": "Members"}],
)


class savings(Variable):
    value_type = float
    entity = Person
    definition_period = MONTH
    label = "Savings"


def unit_test(spm_unit, period, parameters):
    return spm_unit.sum(spm_unit.members("savings", period)) <= LIMIT


def person_test(person, period, parameters):
    return person("savings", period) <= LIMIT


def small_country(entity, formula):
    """Return a country that calculates with a model of two variables."""
    test = type(
        NAME,
        (Variable,),
        {
            "value_type": bool,
            "entity": entity,
            "definition_period": MONTH,
            "label": "Property test",
            "formula": formula,
        },
    )
    system = TaxBenefitSystem([Person, SPMUnit])
    system.add_variables(savings, test)
    country = PolicyEngineCountry.__new__(PolicyEngineCountry)
    country.country_package = SimpleNamespace(Simulation=Simulation)
    country.tax_benefit_system = system
    country._build_simulation = country._build_simulation_standard
    country._axes_result_values = country._axes_result_values_standard
    country._enum_result_name = country._enum_result_name_standard
    return country


@pytest.fixture(scope="module", params=["on the unit", "on each person"])
def country(request):
    if request.param == "on the unit":
        return small_country(SPMUnit, unit_test)
    return small_country(Person, person_test)


def unit_answer(country, savings_by_person, axes=None):
    """Return the unit's answers for 2026 and for December."""
    household = {
        "people": {
            person: {"savings": by_month}
            for person, by_month in savings_by_person.items()
        },
        "spm_units": {
            "home": {
                "members": list(savings_by_person),
                NAME: {"2026": None, "2026-12": None},
            }
        },
    }
    if axes is not None:
        household["axes"] = axes
    filtered = drop_deprecated_inputs(household, country.tax_benefit_system)
    result = country.calculate(copy.deepcopy(filtered.household))
    return restore_old_names(result, filtered.old_names)["spm_units"]["home"][
        NAME
    ]


def over_the_limit_in(*months):
    return {
        f"2026-{month:02d}": LIMIT + 400 if month in months else 0
        for month in range(1, 13)
    }


@pytest.mark.parametrize(
    "ann_over, bo_over, answer",
    [
        ([], [], True),
        # Each fails in another month, but nobody in December.
        ([1], [2], True),
        (range(1, 12), [], True),
        ([12], [], False),
        ([], [12], False),
    ],
)
def test__a_year__is_the_answer_for_december(
    country, ann_over, bo_over, answer
):
    answers = unit_answer(
        country,
        {
            "ann": over_the_limit_in(*ann_over),
            "bo": over_the_limit_in(*bo_over),
        },
    )

    assert answers == {"2026": answer, "2026-12": answer}
    assert type(answers["2026"]) is bool


def test__a_year_along_an_axis__is_december_at_each_step(country):
    answers = unit_answer(
        country,
        {"ann": over_the_limit_in(1), "bo": over_the_limit_in(2)},
        axes=[
            [
                {
                    "name": "savings",
                    "period": "2026-12",
                    "index": 1,
                    "min": 0,
                    "max": 2 * LIMIT,
                    "count": 3,
                }
            ]
        ],
    )

    assert answers == {"2026": [1.0, 1.0, 0.0], "2026-12": [1.0, 1.0, 0.0]}
