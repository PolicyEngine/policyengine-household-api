"""Unit tests for names that a newer US model no longer has in their old place.

Each is read as its successor or dropped, always with a warning. Workers of an
older model version run the same code and must not change any of them.
"""

import copy
import json

import pytest

from policyengine_household_api.utils.variable_validation import (
    validate_household_variables,
)
from policyengine_household_common.deprecated_inputs import (
    REPLACED_VARIABLES,
    drop_deprecated_inputs,
    restore_old_names,
)
from policyengine_household_common.variable_usage_analytics import (
    extract_variable_usage,
)
from tests.fixtures.us_models import (
    OLD_NAMES,
    new_us_model,
    old_us_model,
    uk_model,
)

ALAMEDA = "ca_ala_general_assistance_personal_property_eligible"
DENVER_OLD = "has_co_denver_dhs_elderly_disabled"
DENVER_NEW = "is_co_denver_dhs_elderly_disabled"
REFUNDABLE_OLD = "la_school_readiness_credit_refundable"
REFUNDABLE_NEW = "la_refundable_school_readiness_credit"
NON_REFUNDABLE_OLD = "la_school_readiness_credit_non_refundable"
NON_REFUNDABLE_NEW = "la_non_refundable_school_readiness_credit"

RENAMED = [
    (REFUNDABLE_OLD, REFUNDABLE_NEW),
    (NON_REFUNDABLE_OLD, NON_REFUNDABLE_NEW),
]
IGNORED = [
    "la_school_readiness_credit",
    "la_school_readiness_credit_refundable_eligible",
    "or_healthier_oregon_group",
    "wa_apple_health_group",
    "msp_payment_was_allocated",
]


def request_with(place=None, variables=None, people=("ann", "bo"), axes=None):
    """Return a household whose first group or person in ``place`` is given."""
    household = {
        "people": {name: {"age": {"2026": 40}} for name in people},
        "tax_units": {"home": {"members": list(people)}},
        "spm_units": {"home": {"members": list(people)}},
        "households": {
            "home": {"members": list(people), "state_name": {"2026": "CA"}}
        },
    }
    if place is not None:
        household[place][next(iter(household[place]))].update(variables)
    if axes is not None:
        household["axes"] = axes
    return household


def filtered(household, system=new_us_model):
    """Filter a household and check that the caller's copy is unchanged."""
    original = copy.deepcopy(household)
    result = drop_deprecated_inputs(household, system)
    assert household == original
    return result


def calculated(result, answers):
    """Fill each requested result from ``answers`` and restore old names."""
    household = json.loads(json.dumps(result.household))
    for plural, entities in household.items():
        if plural == "axes":
            continue
        for entity_id, variables in entities.items():
            for name, periods in variables.items():
                if not isinstance(periods, dict):
                    continue
                for period, value in periods.items():
                    if value is None:
                        periods[period] = answers[entity_id, name]
    return restore_old_names(household, result.old_names)


def errors_for(household, system=new_us_model):
    return validate_household_variables(household, system)


class TestRenamedVariables:
    @pytest.mark.parametrize("old, new", RENAMED)
    def test__entry__is_read_as_new_name(self, old, new):
        household = request_with("tax_units", {old: {"2026": 300}})

        result = filtered(household)
        response = calculated(result, {})

        assert errors_for(household) == []
        assert result.household["tax_units"]["home"] == {
            "members": ["ann", "bo"],
            new: {"2026": 300},
        }
        assert response["tax_units"]["home"][old] == {"2026": 300}
        [warning] = result.warnings
        assert warning.message.startswith(
            f"Input `{old}` on `tax_units/home` is deprecated and was read "
            f"as `{new}`. Use `{new}` instead"
        )

    @pytest.mark.parametrize("old, new", RENAMED)
    def test__null__gives_the_result_under_both_names(self, old, new):
        household = request_with("tax_units", {old: {"2026": None}})

        result = filtered(household)
        response = calculated(result, {("home", new): 120.5})

        assert errors_for(household) == []
        assert response["tax_units"]["home"][new] == {"2026": 120.5}
        assert response["tax_units"]["home"][old] == {"2026": 120.5}
        [warning] = result.warnings
        assert warning.message.startswith(
            f"Output `{old}` on `tax_units/home` is deprecated. The result "
            f"is that of `{new}`, given under both names."
        )

    def test__entry_and_null__are_both_kept(self):
        household = request_with(
            "tax_units", {REFUNDABLE_OLD: {"2025": 300, "2026": None}}
        )

        result = filtered(household)
        response = calculated(result, {("home", REFUNDABLE_NEW): 7.0})

        expected = {"2025": 300, "2026": 7.0}
        assert response["tax_units"]["home"][REFUNDABLE_NEW] == expected
        assert response["tax_units"]["home"][REFUNDABLE_OLD] == expected
        [warning] = result.warnings
        assert "was read as" in warning.message
        assert "given under both names" in warning.message

    @pytest.mark.parametrize("new_value", [200, 0])
    def test__both_names_entered__new_one_wins(self, new_value):
        household = request_with(
            "tax_units",
            {
                REFUNDABLE_OLD: {"2026": 300},
                REFUNDABLE_NEW: {"2026": new_value},
            },
        )

        result = filtered(household)
        response = calculated(result, {})

        assert result.household["tax_units"]["home"] == {
            "members": ["ann", "bo"],
            REFUNDABLE_NEW: {"2026": new_value},
        }
        assert REFUNDABLE_OLD not in response["tax_units"]["home"]
        [warning] = result.warnings
        assert (
            f"was read as `{REFUNDABLE_NEW}`, except where the request "
            "already has an entry there for the same period."
            in warning.message
        )

    @pytest.mark.parametrize("old, new", RENAMED)
    @pytest.mark.parametrize("new_value", [None, 200])
    def test__names_in_different_years__are_merged(self, old, new, new_value):
        household = request_with(
            "tax_units", {old: {"2026": 100}, new: {"2025": new_value}}
        )

        result = filtered(household)
        response = calculated(result, {("home", new): 7.0})

        assert result.household["tax_units"]["home"][new] == {
            "2025": new_value,
            "2026": 100,
        }
        assert response["tax_units"]["home"][old] == {"2026": 100}
        assert "except where" not in result.warnings[0].message

    def test__old_entry_and_new_null__gives_the_entry(self):
        household = request_with(
            "tax_units",
            {REFUNDABLE_OLD: {"2026": 300}, REFUNDABLE_NEW: {"2026": None}},
        )

        result = filtered(household)

        assert result.household["tax_units"]["home"][REFUNDABLE_NEW] == {
            "2026": 300
        }

    @pytest.mark.parametrize("new_value", [None, 200])
    def test__old_null_beside_new_name__shows_the_new_value(self, new_value):
        household = request_with(
            "tax_units",
            {
                REFUNDABLE_OLD: {"2026": None},
                REFUNDABLE_NEW: {"2026": new_value},
            },
        )

        result = filtered(household)
        response = calculated(result, {("home", REFUNDABLE_NEW): 9.0})

        expected = {"2026": 9.0 if new_value is None else new_value}
        assert response["tax_units"]["home"][REFUNDABLE_NEW] == expected
        assert response["tax_units"]["home"][REFUNDABLE_OLD] == expected


class TestIgnoredVariables:
    @pytest.mark.parametrize("name", IGNORED)
    def test__entry__is_dropped_with_warning(self, name):
        place = OLD_NAMES[name]
        household = request_with(place, {name: {"2026": True}})

        result = filtered(household)

        assert errors_for(household) == []
        assert result.household == request_with()
        assert calculated(result, {}) == request_with()
        [warning] = result.warnings
        assert f"Input `{name}` on `{place}/" in warning.message
        assert "deprecated and was ignored" in warning.message
        assert warning.message.endswith(REPLACED_VARIABLES[name].hint)

    @pytest.mark.parametrize("name", IGNORED)
    def test__null__says_what_to_ask_for(self, name):
        place = OLD_NAMES[name]
        household = request_with(place, {name: {"2026": None}})

        result = filtered(household)

        assert errors_for(household) == []
        assert result.household == request_with()
        [warning] = result.warnings
        assert f"Output `{name}` on `{place}/" in warning.message
        assert "and its result isn't available. Ask for `" in warning.message
        assert "Input" not in warning.message
        for new_name in REPLACED_VARIABLES[name].points_to:
            assert f"`{new_name}`" in warning.message

    def test__entry_and_null__are_both_named(self):
        name = "la_school_readiness_credit"
        household = request_with(
            "tax_units", {name: {"2025": 100, "2026": None}}
        )

        [warning] = filtered(household).warnings

        assert warning.message == (
            f"Input `{name}` on `tax_units/home` is deprecated and was "
            "ignored for this calculation. "
            f"{REPLACED_VARIABLES[name].hint} Output `{name}` on "
            "`tax_units/home` is deprecated, and its result isn't available. "
            f"Ask for `{REFUNDABLE_NEW}` and `{NON_REFUNDABLE_NEW}` instead."
        )


class TestAlamedaPropertyTest:
    @pytest.mark.parametrize("value", [True, False])
    def test__entry_on_unit__goes_to_every_member(self, value):
        household = request_with("spm_units", {ALAMEDA: {"2026-01": value}})

        result = filtered(household)
        response = calculated(result, {})

        assert errors_for(household) == []
        for person in ("ann", "bo"):
            assert result.household["people"][person][ALAMEDA] == {
                "2026-01": value
            }
        assert ALAMEDA not in result.household["spm_units"]["home"]
        assert response["spm_units"]["home"][ALAMEDA] == {"2026-01": value}
        assert result.warnings[0].message == (
            f"Input `{ALAMEDA}` on `spm_units/home` is deprecated and was "
            f"read as `{ALAMEDA}` on each person in the unit. Use it on each "
            "person instead."
        )

    def test__person_with_own_entry__keeps_it(self):
        household = request_with("spm_units", {ALAMEDA: {"2026": True}})
        household["people"]["ann"][ALAMEDA] = {"2026": False}

        result = filtered(household)

        assert result.household["people"]["ann"][ALAMEDA] == {"2026": False}
        assert result.household["people"]["bo"][ALAMEDA] == {"2026": True}
        [warning] = result.warnings
        assert (
            "on each person in the unit, except where the request already has "
            "an entry there for the same period." in warning.message
        )

    @pytest.mark.parametrize(
        "own, unit, merged",
        [
            # The person's entry covers its own periods, and no other.
            (
                {"2026-01": False},
                {"2026-02": True},
                {"2026-01": False, "2026-02": True},
            ),
            (
                {"2026-01": False},
                {"2026": True},
                {"2026-01": False, "2026": True},
            ),
            ({"2026": 0}, {"2026-02": True}, {"2026": 0}),
            ({"2026": None}, {"2026": True}, {"2026": True}),
        ],
    )
    def test__person_and_unit__are_merged_by_period(self, own, unit, merged):
        household = request_with("spm_units", {ALAMEDA: unit})
        household["people"]["ann"][ALAMEDA] = own

        result = filtered(household)

        assert result.household["people"]["ann"][ALAMEDA] == merged
        assert result.household["people"]["bo"][ALAMEDA] == unit

    def test__every_person_with_own_entry__unit_is_ignored(self):
        household = request_with("spm_units", {ALAMEDA: {"2026": True}})
        for person in household["people"].values():
            person[ALAMEDA] = {"2026": False}

        result = filtered(household)

        for person in result.household["people"].values():
            assert person[ALAMEDA] == {"2026": False}
        assert calculated(result, {})["spm_units"]["home"] == {
            "members": ["ann", "bo"]
        }
        assert "except where the request" in result.warnings[0].message

    @pytest.mark.parametrize(
        "ann, bo, unit",
        [
            (True, True, True),
            (True, False, False),
            (False, False, False),
            (True, None, None),
        ],
    )
    def test__null_on_unit__is_true_only_if_all_are(self, ann, bo, unit):
        household = request_with("spm_units", {ALAMEDA: {"2026-01": None}})

        result = filtered(household)
        response = calculated(
            result, {("ann", ALAMEDA): ann, ("bo", ALAMEDA): bo}
        )

        assert response["people"]["ann"][ALAMEDA] == {"2026-01": ann}
        assert response["people"]["bo"][ALAMEDA] == {"2026-01": bo}
        assert response["spm_units"]["home"][ALAMEDA] == {"2026-01": unit}
        assert (
            "On the unit it is true only if it is true for every person"
            in result.warnings[0].message
        )

    @pytest.mark.parametrize(
        "ann, bo, unit",
        [
            # Each fails in another month, but nobody in December.
            (
                {"2026": True, "2026-01": False},
                {"2026": True, "2026-02": False},
                True,
            ),
            ({"2026": True, "2026-12": False}, {"2026": True}, False),
            ({"2026": "false", "2026-12": "true"}, {"2026": 1}, True),
            ({"2026": None}, {"2026": True}, True),
        ],
    )
    def test__null_for_a_year__is_the_answer_for_december(self, ann, bo, unit):
        household = request_with("spm_units", {ALAMEDA: {"2026": None}})
        household["people"]["ann"][ALAMEDA] = ann
        household["people"]["bo"][ALAMEDA] = bo

        response = calculated(filtered(household), {("ann", ALAMEDA): True})

        assert response["spm_units"]["home"][ALAMEDA] == {"2026": unit}

    @pytest.mark.parametrize("value", [[None], [True], [[None]], {"x": None}])
    def test__value_that_is_no_answer__raises_nothing(self, value):
        # The model refuses most of these, so that is where an error belongs.
        household = request_with("spm_units", {ALAMEDA: {"2026-01": None}})
        household["people"]["ann"][ALAMEDA] = {"2026-01": value}

        response = calculated(filtered(household), {("bo", ALAMEDA): True})

        assert response["people"]["ann"][ALAMEDA] == {"2026-01": value}
        json.dumps(response)

    def test__on_a_person__is_an_ordinary_variable(self):
        household = request_with("people", {ALAMEDA: {"2026": None}})

        result = filtered(household)

        assert result.household == household
        assert result.warnings == []

    def test__on_unit_without_members__is_ignored(self):
        household = request_with("spm_units", {ALAMEDA: {"2026": True}})
        del household["spm_units"]["home"]["members"]

        result = filtered(household)

        assert result.household["spm_units"] == {"home": {}}
        assert ALAMEDA not in result.household["people"]["ann"]
        assert "was ignored" in result.warnings[0].message

    def test__null_on_unit_without_members__says_what_to_ask_for(self):
        household = request_with("spm_units", {ALAMEDA: {"2026": None}})
        del household["spm_units"]["home"]["members"]

        [warning] = filtered(household).warnings

        assert warning.message == (
            f"Output `{ALAMEDA}` on `spm_units/home` is deprecated, and its "
            f"result isn't available. Ask for `{ALAMEDA}` on each person in "
            "the unit instead."
        )


class TestDenverAgeOrDisabilityTest:
    @pytest.mark.parametrize("value", [False, 0, "false"])
    def test__no_for_the_unit__holds_for_every_member(self, value):
        household = request_with("spm_units", {DENVER_OLD: {"2026": value}})

        result = filtered(household)
        response = calculated(result, {})

        assert errors_for(household) == []
        for person in result.household["people"].values():
            assert person[DENVER_NEW] == {"2026": value}
        assert response["spm_units"]["home"][DENVER_OLD] == {"2026": value}
        assert "was read as" in result.warnings[0].message

    @pytest.mark.parametrize("value", [True, 1, "true"])
    def test__yes_for_a_shared_unit__is_ignored(self, value):
        household = request_with("spm_units", {DENVER_OLD: {"2026": value}})

        result = filtered(household)

        assert result.household == request_with()
        assert calculated(result, {}) == request_with()
        assert result.warnings[0].message == (
            f"Input `{DENVER_OLD}` on `spm_units/home` is deprecated and was "
            "ignored for this calculation, because a yes for the unit "
            f"doesn't say which person it means. Use `{DENVER_NEW}` on each "
            "person instead."
        )

    def test__yes_for_a_unit_of_one__means_that_person(self):
        household = request_with(
            "spm_units", {DENVER_OLD: {"2026": True}}, people=("ann",)
        )

        result = filtered(household)

        assert result.household["people"]["ann"][DENVER_NEW] == {"2026": True}
        assert "was read as" in result.warnings[0].message

    def test__each_year__is_read_by_itself(self):
        household = request_with(
            "spm_units",
            {DENVER_OLD: {"2025": False, "2026": True, "2027": None}},
        )

        result = filtered(household)
        response = calculated(
            result, {("ann", DENVER_NEW): False, ("bo", DENVER_NEW): True}
        )

        assert response["people"]["ann"][DENVER_NEW] == {
            "2025": False,
            "2027": False,
        }
        assert response["spm_units"]["home"][DENVER_OLD] == {
            "2025": False,
            "2027": True,
        }
        message = result.warnings[0].message
        assert "Each yes was ignored" in message
        assert "On the unit it is true if it is true for at least" in message

    @pytest.mark.parametrize(
        "ann, bo, unit",
        [(True, False, True), (False, False, False), (False, None, None)],
    )
    def test__null_on_unit__is_true_if_any_is(self, ann, bo, unit):
        household = request_with("spm_units", {DENVER_OLD: {"2026": None}})

        result = filtered(household)
        response = calculated(
            result, {("ann", DENVER_NEW): ann, ("bo", DENVER_NEW): bo}
        )

        assert response["spm_units"]["home"][DENVER_OLD] == {"2026": unit}


class TestAxes:
    @staticmethod
    def axis(name, **fields):
        axis = {"name": name, "period": "2026", "min": 0, "max": 9, "count": 3}
        return axis | fields

    @pytest.mark.parametrize("old, new", RENAMED)
    def test__renamed_axis__is_translated(self, old, new):
        household = request_with(axes=[[self.axis(old)]])

        result = filtered(household)

        assert errors_for(household) == []
        assert result.household["axes"] == [[self.axis(new)]]
        [warning] = result.warnings
        assert (
            f"Input `{old}` on `axes[0][0].name` is deprecated and was read "
            f"as `{new}`." in warning.message
        )

    def test__axes_for_the_same_thing__new_one_wins(self):
        household = request_with(
            axes=[
                [self.axis(REFUNDABLE_OLD)],
                [self.axis(REFUNDABLE_NEW, index=0)],
            ]
        )

        result = filtered(household)

        assert result.household["axes"] == [
            [self.axis(REFUNDABLE_NEW, index=0)]
        ]
        assert (
            "was ignored for this calculation, because another axis varies "
            f"`{REFUNDABLE_NEW}` for the same period and `index`."
            in result.warnings[0].message
        )

    @pytest.mark.parametrize("other", [{"period": "2025"}, {"index": 1}])
    def test__axes_for_another_period_or_index__are_both_kept(self, other):
        household = request_with(
            axes=[
                [self.axis(REFUNDABLE_OLD)],
                [self.axis(REFUNDABLE_NEW, **other)],
            ]
        )

        result = filtered(household)

        assert result.household["axes"] == [
            [self.axis(REFUNDABLE_NEW)],
            [self.axis(REFUNDABLE_NEW, **other)],
        ]
        assert "was read as" in result.warnings[0].message

    @pytest.mark.parametrize("name", [*IGNORED, DENVER_OLD])
    def test__other_axis__is_dropped_with_warning(self, name):
        household = request_with(
            axes=[[self.axis(name), self.axis("employment_income")]]
        )

        result = filtered(household)

        assert errors_for(household) == []
        assert result.household["axes"] == [[self.axis("employment_income")]]
        [warning] = result.warnings
        assert (
            f"Input `{name}` on `axes[0][0].name` is deprecated and was "
            "ignored for this calculation." in warning.message
        )

    def test__alameda_axis__varies_a_person(self):
        household = request_with(axes=[[self.axis(ALAMEDA)]])

        result = filtered(household)

        assert result.household == household
        assert result.warnings == []

    @pytest.mark.parametrize("value", [None, True])
    def test__alameda_axis_and_unit__warns_that_it_varies_one_person(
        self, value
    ):
        axes = [[self.axis(ALAMEDA)]]
        household = request_with(
            "spm_units", {ALAMEDA: {"2026-03": value}}, axes=axes
        )

        result = filtered(household)

        assert result.household["axes"] == axes
        [_, warning] = result.warnings
        assert warning.message == (
            f"Input `{ALAMEDA}` on `axes[0][0].name` now varies one person, "
            "the one at its `index`, and not the whole unit. To vary several "
            "people together, add an axis for each to the same list."
        )

    def test__results_along_an_axis__are_combined_step_by_step(self):
        household = request_with(
            "spm_units",
            {ALAMEDA: {"2026": None}, DENVER_OLD: {"2026": None}},
            axes=[[self.axis("employment_income")]],
        )
        household["people"]["bo"][ALAMEDA] = {"2026": True}

        result = filtered(household)
        response = calculated(
            result,
            {
                ("ann", ALAMEDA): [1.0, 1.0, 0.0],
                ("ann", DENVER_NEW): [0.0, 1.0, 0.0],
                ("bo", DENVER_NEW): [0.0, 0.0, 1.0],
            },
        )

        unit = response["spm_units"]["home"]
        assert unit[ALAMEDA] == {"2026": [1.0, 1.0, 0.0]}
        assert unit[DENVER_OLD] == {"2026": [0.0, 1.0, 1.0]}
        # The model gives numbers along an axis, not true and false.
        assert json.dumps(unit[ALAMEDA]) == '{"2026": [1.0, 1.0, 0.0]}'


class TestWhereTheListDoesNotApply:
    @pytest.mark.parametrize("name, place", OLD_NAMES.items())
    @pytest.mark.parametrize("value", [None, True])
    def test__older_model__keeps_every_old_name(self, name, place, value):
        household = request_with(
            place, {name: {"2026": value}}, axes=[[TestAxes.axis(name)]]
        )

        result = filtered(household, old_us_model)

        assert errors_for(household, old_us_model) == []
        assert json.dumps(result.household) == json.dumps(household)
        assert result.warnings == []
        assert result.old_names == ()

    @pytest.mark.parametrize("name, place", OLD_NAMES.items())
    def test__wrong_place__is_refused_as_before(self, name, place):
        wrong_place = "households"
        household = request_with(wrong_place, {name: {"2026": None}})

        result = filtered(household)
        errors = errors_for(household)

        assert result.household == household
        assert result.warnings == []
        # The model still has the Alameda name, on each person, so only the
        # calculation can tell that a household is the wrong place for it.
        assert len(errors) == (0 if name == ALAMEDA else 1)

    @pytest.mark.parametrize("name, place", OLD_NAMES.items())
    def test__other_country__is_refused_as_before(self, name, place):
        household = request_with(place, {name: {"2026": None}})

        result = filtered(household, uk_model)

        assert result.household == household
        assert result.warnings == []
        assert any(
            error.variable == name for error in errors_for(household, uk_model)
        )

    @pytest.mark.parametrize("system", [None, old_us_model, new_us_model])
    def test__household_without_old_names__is_unchanged(self, system):
        household = request_with(
            "people",
            {"employment_income": {"2026": 1}, "msp": {"2026-01": None}},
            axes=[[TestAxes.axis("employment_income")]],
        )

        result = filtered(household, system)

        assert json.dumps(result.household) == json.dumps(household)
        assert result.warnings == []
        assert restore_old_names(household, result.old_names) is household

    def test__value_that_is_no_period_map__is_left_alone(self):
        household = request_with("tax_units", {REFUNDABLE_OLD: ["2026"]})

        result = filtered(household)

        assert result.household == household
        assert result.warnings == []


def test__usage_counts__call_an_old_name_in_its_old_place_deprecated():
    household = request_with(
        "tax_units", {REFUNDABLE_OLD: {"2026": None}, "nonsense": {}}
    )
    household["people"]["ann"] |= {REFUNDABLE_OLD: {}, ALAMEDA: {}}
    household["spm_units"]["home"][ALAMEDA] = {"2026": None}

    status = {
        (summary.variable_name, summary.entity_type): (
            summary.availability_status
        )
        for summary in extract_variable_usage(household, new_us_model)
    }

    assert status[REFUNDABLE_OLD, "tax_unit"] == "deprecated_allowlisted"
    assert status[REFUNDABLE_OLD, "person"] == "unsupported"
    assert status[ALAMEDA, "spm_unit"] == "deprecated_allowlisted"
    assert status[ALAMEDA, "person"] == "supported"
    assert status["nonsense", "tax_unit"] == "unsupported"
    assert status["age", "person"] == "supported"
