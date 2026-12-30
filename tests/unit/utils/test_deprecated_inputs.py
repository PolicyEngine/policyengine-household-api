"""Unit tests for the deprecated-input warn-and-drop helper.

`drop_deprecated_inputs` returns a household copy with removed/renamed
model variables stripped before validation so partners who still pass
them get a structured warning + working response instead of a
`VariableNotFoundError` HTTP 500 from the engine.
"""

import copy
import itertools
from types import SimpleNamespace

import pytest

from policyengine_household_common.deprecated_inputs import (
    DEPRECATED_VARIABLES,
    REPLACED_VARIABLES,
    DeprecatedInputsResult,
    DeprecatedVariableWarning,
    drop_deprecated_inputs,
    is_ignored_name,
)

ALAMEDA = "ca_ala_general_assistance_personal_property_eligible"

# Where policyengine-us 2.239.23 has the names that 2.299.4 replaced.
OLD_PLACES = {
    "la_school_readiness_credit": "tax_units",
    "la_school_readiness_credit_refundable": "tax_units",
    "la_school_readiness_credit_non_refundable": "tax_units",
    "la_school_readiness_credit_refundable_eligible": "tax_units",
    ALAMEDA: "spm_units",
    "has_co_denver_dhs_elderly_disabled": "spm_units",
    "or_healthier_oregon_group": "people",
    "wa_apple_health_group": "people",
    "msp_payment_was_allocated": "people",
}


def model_with(places):
    """Return a stand-in for a model with variables on the given entities."""
    return SimpleNamespace(
        variables={
            name: SimpleNamespace(entity=SimpleNamespace(plural=plural))
            for name, plural in places.items()
        }
    )


US = {"age": "people", "state_fips": "households"}
OLD_MODEL = model_with({**OLD_PLACES, **US})
NEW_MODEL = model_with({ALAMEDA: "people", **US})
UK_MODEL = model_with({"age": "people"})


def household_with(name, place, value=None, period="2026", axes=None):
    household = {
        "people": {"you": {"age": {"2026": 40}}},
        "tax_units": {"tax_unit": {"members": ["you"]}},
        "spm_units": {"spm_unit": {"members": ["you"]}},
        "households": {"household": {"members": ["you"]}},
    }
    next(iter(household[place].values()))[name] = {period: value}
    return household if axes is None else {**household, "axes": axes}


class TestReplacedVariables:
    @pytest.mark.parametrize("name, place", OLD_PLACES.items())
    def test__newer_model__drops_the_old_name(self, name, place):
        household = household_with(name, place)

        result = drop_deprecated_inputs(household, NEW_MODEL)

        del household[place][next(iter(household[place]))][name]
        assert result.household == household
        [warning] = result.warnings
        assert warning.message.startswith(f"Input `{name}` on `{place}/")
        assert warning.message.endswith(REPLACED_VARIABLES[name])

    def test__newer_model__drops_an_axis_and_keeps_the_others(self):
        axes = [
            [{"name": "la_school_readiness_credit"}, {"name": "age"}],
            [{"name": ALAMEDA}],
        ]
        household = household_with("age", "people", 40, axes=axes)

        result = drop_deprecated_inputs(household, NEW_MODEL)

        assert result.household["axes"] == [
            [{"name": "age"}],
            [{"name": ALAMEDA}],
        ]
        [warning] = result.warnings
        assert "axes[0][0].name" in warning.message

    @pytest.mark.parametrize("name, place", OLD_PLACES.items())
    def test__other_country__leaves_the_name_to_validation(self, name, place):
        household = household_with(name, place)

        result = drop_deprecated_inputs(household, UK_MODEL)

        assert result.household == household
        assert result.warnings == []
        assert not is_ignored_name(name, UK_MODEL)
        assert is_ignored_name(name, NEW_MODEL)

    def test__name_that_moved_to_people__stays_on_a_person(self):
        household = household_with(ALAMEDA, "people")

        result = drop_deprecated_inputs(household, NEW_MODEL)

        assert result.household == household
        assert result.warnings == []

    def test__older_model__sees_every_request_unchanged(self):
        for name, place, value, period, axis in itertools.product(
            OLD_PLACES,
            ("people", "tax_units", "spm_units", "households"),
            (None, True, 100),
            ("2026", "2026-03"),
            (None, "age", *OLD_PLACES),
        ):
            axes = axis and [[{"name": axis, "period": period, "count": 2}]]
            household = household_with(name, place, value, period, axes)

            result = drop_deprecated_inputs(household, OLD_MODEL)

            assert result == drop_deprecated_inputs(household)
            assert result.household == household
            assert result.warnings == []


class TestDropDeprecatedInputs:
    def test__deprecated_variable__is_dropped_with_warning(self):
        household = {
            "people": {
                "you": {
                    "age": {"2025": 49},
                    "medical_out_of_pocket_expenses": {"2025": 0},
                }
            }
        }
        original = copy.deepcopy(household)

        result = drop_deprecated_inputs(household)
        cleaned = result.household
        warnings = result.warnings

        assert "medical_out_of_pocket_expenses" not in cleaned["people"]["you"]
        assert household == original
        assert cleaned["people"]["you"]["age"] == {"2025": 49}
        assert len(warnings) == 1
        assert isinstance(result, DeprecatedInputsResult)
        assert isinstance(warnings[0], DeprecatedVariableWarning)
        assert warnings[0].variable == "medical_out_of_pocket_expenses"
        assert warnings[0].entity_plural == "people"
        assert warnings[0].entity_id == "you"
        assert "other_medical_expenses" in warnings[0].hint

    def test__no_deprecated_variables__returns_empty(self):
        household = {
            "people": {"you": {"age": {"2025": 49}}},
            "households": {"household": {"members": ["you"]}},
        }
        original = copy.deepcopy(household)

        result = drop_deprecated_inputs(household)

        assert result.warnings == []
        assert result.household == household
        assert result.household is not household
        assert household == original

    def test__deprecated_variable_on_multiple_people__warns_each(self):
        household = {
            "people": {
                "you": {
                    "medical_out_of_pocket_expenses": {"2025": 100},
                },
                "spouse": {
                    "medical_out_of_pocket_expenses": {"2025": 200},
                },
            }
        }
        original = copy.deepcopy(household)

        result = drop_deprecated_inputs(household)
        warnings = result.warnings

        assert len(warnings) == 2
        ids = {w.entity_id for w in warnings}
        assert ids == {"you", "spouse"}
        assert result.household["people"]["you"] == {}
        assert result.household["people"]["spouse"] == {}
        assert household == original

    def test__list_valued_entity_group__is_skipped_safely(self):
        # `axes` is a list at the household level, not an entity dict.
        # The helper must skip it without raising.
        household = {
            "people": {"you": {"age": {"2025": 49}}},
            "axes": [[{"name": "employment_income", "count": 5}]],
        }
        original = copy.deepcopy(household)

        result = drop_deprecated_inputs(household)

        assert result.warnings == []
        assert result.household["axes"] == [
            [{"name": "employment_income", "count": 5}]
        ]
        assert household == original

    def test__deprecated_axis_name__is_dropped_with_warning(self):
        household = {
            "people": {"you": {"age": {"2025": 49}}},
            "axes": [
                [
                    {
                        "name": "medical_out_of_pocket_expenses",
                        "period": "2025",
                        "min": 0,
                        "max": 100,
                        "count": 2,
                    },
                    {
                        "name": "employment_income",
                        "period": "2025",
                        "min": 0,
                        "max": 100,
                        "count": 2,
                    },
                ]
            ],
        }
        original = copy.deepcopy(household)

        result = drop_deprecated_inputs(household)
        warnings = result.warnings

        assert result.household["axes"] == [
            [
                {
                    "name": "employment_income",
                    "period": "2025",
                    "min": 0,
                    "max": 100,
                    "count": 2,
                }
            ]
        ]
        assert len(warnings) == 1
        assert warnings[0].entity_plural == "axes"
        assert warnings[0].entity_id == "0][0"
        assert "axes[0][0].name" in warnings[0].message
        assert household == original

    def test__only_deprecated_axis_names__removes_axes_key(self):
        household = {
            "people": {"you": {"age": {"2025": 49}}},
            "axes": [
                [
                    {
                        "name": "medical_out_of_pocket_expenses",
                        "period": "2025",
                        "min": 0,
                        "max": 100,
                        "count": 2,
                    }
                ]
            ],
        }
        original = copy.deepcopy(household)

        result = drop_deprecated_inputs(household)

        assert "axes" not in result.household
        assert len(result.warnings) == 1
        assert household == original

    def test__list_valued_variable__is_not_misinterpreted(self):
        # `members` is a list-valued slot on entity groups; the helper must
        # not try to mutate it.
        household = {
            "spm_units": {
                "spm_unit": {
                    "members": ["you"],
                    "snap": {"2025": None},
                }
            }
        }
        original = copy.deepcopy(household)

        result = drop_deprecated_inputs(household)

        assert result.warnings == []
        assert result.household["spm_units"]["spm_unit"]["members"] == ["you"]
        assert household == original

    def test__warning_message_includes_variable_entity_and_hint(self):
        warning = DeprecatedVariableWarning(
            variable="medical_out_of_pocket_expenses",
            entity_plural="people",
            entity_id="you",
            hint=DEPRECATED_VARIABLES["medical_out_of_pocket_expenses"],
        )

        msg = warning.message

        assert "medical_out_of_pocket_expenses" in msg
        assert "people/you" in msg
        assert "other_medical_expenses" in msg
        assert "deprecated" in msg.lower()
