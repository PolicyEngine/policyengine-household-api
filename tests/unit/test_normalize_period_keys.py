"""Tests for the YEAR-key -> 12-monthly-keys normalization.

The normalizer makes the household API behave like the hosted v1 API
(api.policyengine.org) when partners send a YEAR-period key on a
MONTH-defined variable. See issue #1489.

These tests drive the public-ish entry point ``_normalize_period_keys``
with real variables from the policyengine-us system so the value-type
branch (numeric vs. bool/str/enum) is exercised end-to-end.
"""

import json
from copy import deepcopy
from math import fsum

import pytest
from hypothesis import example, given, settings, strategies as st
from policyengine_core.periods import period

from policyengine_household_api.country import (
    COUNTRIES,
    _normalize_period_keys,
    validate_period_budgets,
    validate_period_keys,
)


@pytest.fixture(scope="module")
def us_system():
    return COUNTRIES["us"].tax_benefit_system


_YEARS = ("2026", "2027")
_MONTH_KEYS = {
    year: tuple(f"{year}-{month:02d}" for month in range(1, 13))
    for year in _YEARS
}
_PERIOD_KEYS = (*_YEARS, *_MONTH_KEYS["2026"], *_MONTH_KEYS["2027"])
_AMOUNTS = st.integers(-(10**6), 10**6).map(lambda cents: cents / 100)
_MONTHLY_VALUES = st.one_of(
    _AMOUNTS, st.none(), st.booleans(), st.sampled_from(["0", "1", "-2"])
)
_UNSUPPORTED_KEYS = (
    "year:2026:2",
    "month:2026-01:3",
    "year:2026-02",
    "month:2026-01-02",
    "2026-01-01",
    "ETERNITY",
)


def _income_household(period_map):
    return {"spm_units": {"spm_unit_1": {"snap_earned_income": period_map}}}


def _income_request_household(period_map):
    household = _income_household(period_map)
    household["people"] = {"person_1": {}}
    household["spm_units"]["spm_unit_1"]["members"] = ["person_1"]
    return household


def _calculate_income(client, period_map):
    return client.post(
        "/us/calculate",
        json={"household": _income_request_household(period_map)},
    )


@settings(max_examples=200)
@given(
    income=st.dictionaries(
        st.sampled_from(
            (*_PERIOD_KEYS, "year:2026", "2026-1", "month:2027-01")
        ),
        _MONTHLY_VALUES,
        max_size=12,
    ),
    incarcerated=st.dictionaries(
        st.sampled_from(_PERIOD_KEYS), st.none() | st.booleans(), max_size=12
    ),
    employment=st.dictionaries(
        st.sampled_from(_PERIOD_KEYS), st.none() | _AMOUNTS, max_size=12
    ),
)
@example(
    income={"year:2026": 12, "2026": None, "2026-01": None, "2027": None},
    incarcerated={"2026": True, "2026-01": None, "2027": False},
    employment={"2026": 12, "2027": None},
)
def test_accepted_period_maps_normalize_idempotently(
    us_system, income, incarcerated, employment
):
    household = _income_household(income)
    household["people"] = {
        "person_1": {
            "is_incarcerated": incarcerated,
            "employment_income": employment,
        }
    }
    original = deepcopy(household)
    validate_period_keys(household, us_system)
    validate_period_budgets(household, us_system)
    normalized = _normalize_period_keys(household, us_system)
    assert household == original
    assert _normalize_period_keys(normalized, us_system) == normalized

    person = normalized["people"]["person_1"]
    assert person["employment_income"] == employment
    for given_map, expanded in (
        (income, normalized["spm_units"]["spm_unit_1"]["snap_earned_income"]),
        (incarcerated, person["is_incarcerated"]),
    ):
        assert all(
            key in expanded for key, v in given_map.items() if v is None
        )
        assert all(
            value is None
            for key, value in expanded.items()
            if period(key).unit == "year"
        )


@settings(max_examples=200)
@given(
    annual_2026=_AMOUNTS,
    annual_2027=_AMOUNTS,
    months_2026=st.dictionaries(
        st.sampled_from(_MONTH_KEYS["2026"]), _MONTHLY_VALUES, max_size=11
    ),
    months_2027=st.dictionaries(
        st.sampled_from(_MONTH_KEYS["2027"]), _MONTHLY_VALUES, max_size=11
    ),
)
@example(
    annual_2026=0,
    annual_2027=0,
    months_2026={"2026-01": "1"},
    months_2027={"2027-01": True, "2027-02": None},
)
@example(
    annual_2026=1,
    annual_2027=0,
    months_2026={"2026-01": 10**16},
    months_2027={},
)
def test_partial_monthly_overrides_conserve_each_annual_total(
    us_system, annual_2026, annual_2027, months_2026, months_2027
):
    household = _income_household(
        {
            "2026": annual_2026,
            "2027": annual_2027,
            **months_2026,
            **months_2027,
        }
    )
    normalized = _normalize_period_keys(household, us_system)
    expanded = normalized["spm_units"]["spm_unit_1"]["snap_earned_income"]
    for year, total, months in (
        ("2026", annual_2026, months_2026),
        ("2027", annual_2027, months_2027),
    ):
        assert fsum(float(expanded[key]) for key in _MONTH_KEYS[year]) == (
            pytest.approx(total, rel=1e-12, abs=1e-8)
        )
        for key, value in months.items():
            if value is not None:
                assert type(expanded[key]) is type(value)
                assert expanded[key] == value


@settings(max_examples=200)
@given(
    cents=st.lists(st.integers(-(10**6), 10**6), min_size=12, max_size=12),
    delta=st.sampled_from([0, -1, 1]),
    january=st.sampled_from(["numeric", "missing", "null", "string", "bool"]),
)
@example(cents=[10, 20] + [0] * 10, delta=0, january="numeric")
@example(cents=[10, 20] + [0] * 10, delta=1, january="numeric")
@example(cents=[100] + [0] * 11, delta=1, january="string")
@example(cents=[100] + [0] * 11, delta=-1, january="bool")
def test_budget_rejects_exactly_full_months_with_different_decimal_total(
    us_system, cents, delta, january
):
    months = dict(zip(_MONTH_KEYS["2026"], (c / 100 for c in cents)))
    expected_cents = sum(cents)
    if january in ("missing", "null"):
        expected_cents -= cents[0]
        months.pop("2026-01")
        if january == "null":
            months["2026-01"] = None
    elif january in ("string", "bool"):
        expected_cents += 100 - cents[0]
        months["2026-01"] = "1" if january == "string" else True
    months["2026"] = (expected_cents + delta) / 100
    household = _income_household(months)
    if january in ("missing", "null") or delta == 0:
        validate_period_budgets(household, us_system)
        _normalize_period_keys(household, us_system)
    else:
        with pytest.raises(ValueError, match="Inconsistent input"):
            validate_period_budgets(household, us_system)


@settings(max_examples=200)
@given(key=st.sampled_from(_UNSUPPORTED_KEYS), value=st.none() | _AMOUNTS)
def test_unsupported_core_keys_are_rejected_for_monthly_variables(
    us_system, key, value
):
    assert period(key) is not None
    with pytest.raises(ValueError, match="Invalid period key"):
        validate_period_keys(_income_household({key: value}), us_system)


def test_eternity_key_on_eternity_defined_variable(us_system):
    household = {
        "people": {"person_1": {"is_household_head": {"ETERNITY": True}}}
    }
    validate_period_keys(household, us_system)
    assert _normalize_period_keys(household, us_system) == household


def test_single_calendar_aliases_share_one_annual_budget(us_system):
    household = _income_household({"year:2026": 12, "2026-01": 1, "2026-1": 6})
    validate_period_keys(household, us_system)
    validate_period_budgets(household, us_system)
    expanded = _normalize_period_keys(household, us_system)["spm_units"][
        "spm_unit_1"
    ]["snap_earned_income"]
    assert expanded["2026-01"] == 6
    assert fsum(expanded.values()) == pytest.approx(12)


def test_large_explicit_months_do_not_hide_a_budget_mismatch(us_system):
    months = dict.fromkeys(_MONTH_KEYS["2026"], 0)
    months.update({"2026": 10**16, "2026-01": 10**16, "2026-02": 1})
    with pytest.raises(ValueError, match="10000000000000001"):
        validate_period_budgets(_income_household(months), us_system)


@pytest.mark.parametrize(
    "inputs,expected",
    [
        (
            {"month:2026-01": 125, "2026-01": None},
            {"month:2026-01": 125, "2026-01": 125.0},
        ),
        (
            {"year:2026": "1200", "2026": None, "2026-06": "600"},
            {
                "year:2026": "1200",
                "2026": pytest.approx(1200),
                "2026-06": "600",
            },
        ),
    ],
)
def test_input_alias_supplies_canonical_output(client, inputs, expected):
    response = _calculate_income(client, inputs)
    assert response.status_code == 200
    result = response.get_json()["result"]["spm_units"]["spm_unit_1"]
    assert result["snap_earned_income"] == expected


@pytest.mark.parametrize(
    "annual,january",
    [
        (262144.01, 262144.01),
        ("262144.01", 262144.01),
        (262144.01, "262144.01"),
        ("+262144.01", 262144.01),
        (262144.01, "+262144.01"),
        ("262144 + .01", 262144.01),
    ],
)
def test_quoted_decimal_matches_numeric_full_year_budget(
    client, annual, january
):
    inputs = dict.fromkeys(_MONTH_KEYS["2026"], 0)
    inputs.update({"2026": annual, "2026-01": january})

    response = _calculate_income(client, inputs)

    assert response.status_code == 200
    result = response.get_json()["result"]["spm_units"]["spm_unit_1"]
    assert result["snap_earned_income"] == inputs


@pytest.mark.parametrize(
    "amount", ["10000000000000000.1", "+10000000000000000.1"]
)
@pytest.mark.parametrize("period_key", ["2026", "2026-01"])
def test_full_year_budget_preserves_quoted_decimal_digits(
    client, amount, period_key
):
    inputs = dict.fromkeys(_MONTH_KEYS["2026"], 0)
    inputs.update({"2026": 10**16, "2026-01": 10**16, period_key: amount})

    response = _calculate_income(client, inputs)

    assert response.status_code == 400
    assert "Inconsistent input" in response.get_json()["message"]


@pytest.mark.parametrize(
    "amount", ["10000000000000000.1", "+10000000000000000.1"]
)
def test_quoted_decimal_remainder_preserves_small_share(client, amount):
    inputs = dict.fromkeys(_MONTH_KEYS["2026"], 0)
    inputs.update({"2026": amount, "2026-01": 10**16, "2026-12": None})

    response = _calculate_income(client, inputs)

    assert response.status_code == 200
    result = response.get_json()["result"]["spm_units"]["spm_unit_1"]
    assert result["snap_earned_income"]["2026-12"] == pytest.approx(0.1)


@pytest.mark.parametrize("encoded_amount", ["1e309", '"Infinity"'])
def test_nonfinite_explicit_month_returns_400(client, encoded_amount):
    inputs = dict.fromkeys(_MONTH_KEYS["2026"], 0)
    inputs.update({"2026": 12, "2026-01": "test_nonfinite_amount"})
    body = json.dumps({"household": _income_request_household(inputs)})
    body = body.replace('"test_nonfinite_amount"', encoded_amount)

    response = client.post(
        "/us/calculate", data=body, content_type="application/json"
    )

    assert response.status_code == 400
    assert response.get_json()["message"] == (
        "Expected a finite monthly amount for `snap_earned_income` in 2026-01."
    )


def test_explicit_month_outside_model_range_returns_400(client):
    inputs = dict.fromkeys(_MONTH_KEYS["2026"], 0)
    inputs.update({"2026": 1e40, "2026-01": 1e40})

    response = _calculate_income(client, inputs)

    assert response.status_code == 400
    assert response.get_json()["message"] == (
        "Monthly amount for `snap_earned_income` in 2026-01 "
        "is outside the supported numeric range."
    )


@pytest.mark.parametrize(
    "annual", [1e308, 3e38], ids=["python-float", "model-float"]
)
def test_unrepresentable_monthly_share_returns_400(client, annual):
    inputs = dict.fromkeys(_MONTH_KEYS["2026"][:-1], -annual)
    inputs.update({"2026": annual, "2026-12": None})

    response = _calculate_income(client, inputs)

    assert response.status_code == 400
    assert response.get_json()["message"] == (
        "Monthly remainder for `snap_earned_income` in 2026 "
        "is outside the supported numeric range."
    )


def test_unrepresentable_monthly_integer_share_returns_400(client):
    household = {
        "people": {
            "person_1": {"current_pregnancy_month": {"2026": 12 * 2**31}}
        }
    }

    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 400
    assert response.get_json()["message"] == (
        "Monthly remainder for `current_pregnancy_month` in 2026 "
        "is outside the supported numeric range."
    )


# ---------------------------------------------------------------------------
# _normalize_period_keys: numeric MONTH-defined variables
# ---------------------------------------------------------------------------


class TestNumericMonthDefinedVariable:
    """`snap_earned_income` is a MONTH-defined float in policyengine_us."""

    def test__year_only__splits_value_across_twelve_months(self, us_system):
        household = {
            "spm_units": {
                "spm_unit_1": {"snap_earned_income": {"2026": 31932}}
            }
        }

        normalized = _normalize_period_keys(household, us_system)

        snap_map = normalized["spm_units"]["spm_unit_1"]["snap_earned_income"]
        assert "2026" not in snap_map
        for month in range(1, 13):
            assert snap_map[f"2026-{month:02d}"] == 2661.0

    def test__year_plus_partial_months__remainder_distributes_to_unset(
        self, us_system
    ):
        # Annual $1200 with explicit June=$600 → remainder $600 split over
        # the other 11 months as an unrounded float (matches v1 — see
        # /tmp/v1_breakdown probe). Engine consumes the float directly.
        household = {
            "spm_units": {
                "spm_unit_1": {
                    "snap_earned_income": {"2026": 1200, "2026-06": 600}
                }
            }
        }

        normalized = _normalize_period_keys(household, us_system)

        snap_map = normalized["spm_units"]["spm_unit_1"]["snap_earned_income"]
        assert snap_map["2026-06"] == 600
        assert snap_map["2026-01"] == pytest.approx(600 / 11)
        assert snap_map["2026-12"] == pytest.approx(600 / 11)
        assert "2026" not in snap_map

    def test__year_plus_months_summing_to_year__unset_months_zero(
        self, us_system
    ):
        # Annual $600 with explicit Jan+Feb=$300+$300 → remainder $0 →
        # other 10 months get $0.
        household = {
            "spm_units": {
                "spm_unit_1": {
                    "snap_earned_income": {
                        "2026": 600,
                        "2026-01": 300,
                        "2026-02": 300,
                    }
                }
            }
        }

        normalized = _normalize_period_keys(household, us_system)

        snap_map = normalized["spm_units"]["spm_unit_1"]["snap_earned_income"]
        assert snap_map["2026-01"] == 300
        assert snap_map["2026-02"] == 300
        for month in range(3, 13):
            assert snap_map[f"2026-{month:02d}"] == 0.0

    def test__year_plus_all_twelve_months__year_key_dropped(self, us_system):
        # All 12 months explicit and consistent with the annual total —
        # the YEAR key just disappears, every month keeps its explicit value.
        explicit = {f"2026-{m:02d}": 100 for m in range(1, 13)}
        explicit["2026"] = 1200
        household = {
            "spm_units": {"spm_unit_1": {"snap_earned_income": explicit}}
        }

        normalized = _normalize_period_keys(household, us_system)

        snap_map = normalized["spm_units"]["spm_unit_1"]["snap_earned_income"]
        assert "2026" not in snap_map
        for month in range(1, 13):
            assert snap_map[f"2026-{month:02d}"] == 100

    def test__null_year_output__year_key_left_intact(self, us_system):
        # Output requests must keep the YEAR key so the engine sums the months.
        household = {"spm_units": {"spm_unit_1": {"snap": {"2026": None}}}}

        normalized = _normalize_period_keys(household, us_system)

        assert normalized["spm_units"]["spm_unit_1"]["snap"] == {"2026": None}

    def test__monthly_only__not_touched(self, us_system):
        household = {
            "spm_units": {
                "spm_unit_1": {"snap_earned_income": {"2026-01": 3000}}
            }
        }

        normalized = _normalize_period_keys(household, us_system)

        assert normalized["spm_units"]["spm_unit_1"]["snap_earned_income"] == {
            "2026-01": 3000
        }


# ---------------------------------------------------------------------------
# _normalize_period_keys: bool / enum / string MONTH-defined variables
# ---------------------------------------------------------------------------


class TestNonNumericMonthDefinedVariable:
    def test__boolean_year_key__broadcasts_true_unchanged(self, us_system):
        # `is_incarcerated` is a MONTH-defined bool. The annual `True` must
        # broadcast to True for every month — must NOT be coerced to
        # `True / 12 == 0.0833`. The numeric guard catches `bool ⊂ int`.
        household = {
            "people": {"person_1": {"is_incarcerated": {"2026": True}}}
        }

        normalized = _normalize_period_keys(household, us_system)

        flag_map = normalized["people"]["person_1"]["is_incarcerated"]
        for month in range(1, 13):
            assert flag_map[f"2026-{month:02d}"] is True

    def test__boolean_year_key__broadcasts_false_unchanged(self, us_system):
        household = {
            "people": {"person_1": {"is_incarcerated": {"2026": False}}}
        }

        normalized = _normalize_period_keys(household, us_system)

        flag_map = normalized["people"]["person_1"]["is_incarcerated"]
        for month in range(1, 13):
            assert flag_map[f"2026-{month:02d}"] is False

    def test__enum_year_key__broadcasts_unchanged(self, us_system):
        # `snap_utility_allowance_type` is a MONTH-defined Enum.
        household = {
            "spm_units": {
                "spm_unit_1": {"snap_utility_allowance_type": {"2026": "SUA"}}
            }
        }

        normalized = _normalize_period_keys(household, us_system)

        utility_map = normalized["spm_units"]["spm_unit_1"][
            "snap_utility_allowance_type"
        ]
        for month in range(1, 13):
            assert utility_map[f"2026-{month:02d}"] == "SUA"

    def test__enum_year_input_with_monthly_output_request__gets_filled(
        self, us_system
    ):
        # Year input + null output request on a specific month: the year
        # value must reach that month so the engine doesn't read None and
        # return the variable's default.
        household = {
            "spm_units": {
                "spm_unit_1": {
                    "snap_utility_allowance_type": {
                        "2026": "SUA",
                        "2026-06": None,
                    }
                }
            }
        }

        normalized = _normalize_period_keys(household, us_system)

        utility_map = normalized["spm_units"]["spm_unit_1"][
            "snap_utility_allowance_type"
        ]
        for month in range(1, 13):
            assert utility_map[f"2026-{month:02d}"] == "SUA"

    def test__enum_year_input_with_explicit_month_override__month_wins(
        self, us_system
    ):
        # `{"2026": "SUA", "2026-06": "LUA"}` -> June is LUA; other months
        # inherit the year-input "SUA". This lets partners express "SUA all
        # year except June".
        household = {
            "spm_units": {
                "spm_unit_1": {
                    "snap_utility_allowance_type": {
                        "2026": "SUA",
                        "2026-06": "LUA",
                    }
                }
            }
        }

        normalized = _normalize_period_keys(household, us_system)

        utility_map = normalized["spm_units"]["spm_unit_1"][
            "snap_utility_allowance_type"
        ]
        assert utility_map["2026-06"] == "LUA"
        for month in [1, 2, 3, 4, 5, 7, 8, 9, 10, 11, 12]:
            assert utility_map[f"2026-{month:02d}"] == "SUA"


# ---------------------------------------------------------------------------
# _normalize_period_keys: edges
# ---------------------------------------------------------------------------


class TestNormalizerEdges:
    def test__year_defined_variable__left_alone(self, us_system):
        # `employment_income` is YEAR-defined — annual key is correct as-is.
        household = {
            "people": {"person_1": {"employment_income": {"2026": 31932}}}
        }

        normalized = _normalize_period_keys(household, us_system)

        assert normalized["people"]["person_1"]["employment_income"] == {
            "2026": 31932
        }

    def test__year_defined_enum__left_alone(self, us_system):
        # `state_name` is YEAR-defined Enum — annual key is correct as-is.
        household = {
            "households": {"household_1": {"state_name": {"2026": "WA"}}}
        }

        normalized = _normalize_period_keys(household, us_system)

        assert normalized["households"]["household_1"]["state_name"] == {
            "2026": "WA"
        }

    def test__unknown_variable__left_alone(self, us_system):
        # Unknown variable names must not blow up the normalizer.
        household = {
            "spm_units": {"spm_unit_1": {"not_a_real_variable": {"2026": 999}}}
        }

        normalized = _normalize_period_keys(household, us_system)

        assert normalized["spm_units"]["spm_unit_1"][
            "not_a_real_variable"
        ] == {"2026": 999}

    def test__axes_key__skipped(self, us_system):
        # `axes` is a list — the normalizer must not misread it as an
        # entity-plural map.
        household = {
            "axes": [{"name": "employment_income", "count": 5}],
            "spm_units": {
                "spm_unit_1": {"snap_earned_income": {"2026": 1200}}
            },
        }

        normalized = _normalize_period_keys(household, us_system)

        # The list survives untouched.
        assert normalized["axes"] == [
            {"name": "employment_income", "count": 5}
        ]
        # The MONTH var is still expanded.
        assert (
            normalized["spm_units"]["spm_unit_1"]["snap_earned_income"][
                "2026-06"
            ]
            == 100
        )

    def test__unparseable_period_key__normalizer_does_not_crash(
        self, us_system
    ):
        # ``validate_period_keys`` rejects this case at the endpoint
        # boundary; the normalizer is downstream and should still be
        # robust if a malformed key ever reaches it (defense in depth).
        household = {
            "spm_units": {
                "spm_unit_1": {"snap_earned_income": {"not-a-period": 100}}
            }
        }

        normalized = _normalize_period_keys(household, us_system)

        assert normalized["spm_units"]["spm_unit_1"]["snap_earned_income"] == {
            "not-a-period": 100
        }

    def test__original_household_not_mutated(self, us_system):
        # The normalizer must return a fresh dict so the response can echo
        # the partner's keys verbatim.
        household = {
            "spm_units": {"spm_unit_1": {"snap_earned_income": {"2026": 1200}}}
        }

        normalized = _normalize_period_keys(household, us_system)

        assert household["spm_units"]["spm_unit_1"]["snap_earned_income"] == {
            "2026": 1200
        }
        # And the returned dict is a different object.
        assert normalized is not household


# ---------------------------------------------------------------------------
# validate_period_keys: malformed period keys -> 400
# ---------------------------------------------------------------------------


class TestValidatePeriodKeys:
    def test__well_formed_year_and_month_keys__no_error(self, us_system):
        household = {
            "spm_units": {
                "spm_unit_1": {
                    "snap_earned_income": {"2026": 1200, "2026-06": 100}
                }
            }
        }

        validate_period_keys(household, us_system)  # must not raise

    def test__unparseable_period_key__raises(self, us_system):
        household = {
            "spm_units": {
                "spm_unit_1": {"snap_earned_income": {"not-a-period": 100}}
            }
        }

        with pytest.raises(ValueError, match="Invalid period key"):
            validate_period_keys(household, us_system)

    def test__error_message_names_variable_and_entity(self, us_system):
        household = {
            "spm_units": {
                "spm_unit_1": {"snap_earned_income": {"2026/13": 100}}
            }
        }

        with pytest.raises(ValueError) as exc:
            validate_period_keys(household, us_system)

        message = str(exc.value)
        assert "2026/13" in message
        assert "snap_earned_income" in message
        assert "spm_units/spm_unit_1" in message

    def test__unknown_variable_skipped__no_error(self, us_system):
        # Pydantic catches unknown variable names upstream; the validator
        # walks past them rather than producing a confusing error.
        household = {
            "spm_units": {
                "spm_unit_1": {"not_a_real_variable": {"not-a-period": 100}}
            }
        }

        validate_period_keys(household, us_system)  # must not raise

    def test__axes_list_skipped__no_error(self, us_system):
        # `axes` is a list — the validator must skip it without erroring.
        household = {
            "axes": [{"name": "employment_income", "count": 5}],
            "spm_units": {
                "spm_unit_1": {"snap_earned_income": {"2026": 1200}}
            },
        }

        validate_period_keys(household, us_system)  # must not raise


# ---------------------------------------------------------------------------
# validate_period_budgets: explicit months exceeding annual -> 400
# ---------------------------------------------------------------------------


class TestValidatePeriodBudgets:
    def test__explicit_months_below_annual__no_error(self, us_system):
        household = {
            "spm_units": {
                "spm_unit_1": {
                    "snap_earned_income": {"2026": 1200, "2026-06": 600}
                }
            }
        }

        validate_period_budgets(household, us_system)  # must not raise

    def test__explicit_months_equal_annual__no_error(self, us_system):
        household = {
            "spm_units": {
                "spm_unit_1": {
                    "snap_earned_income": {
                        "2026": 600,
                        "2026-01": 300,
                        "2026-02": 300,
                    }
                }
            }
        }

        validate_period_budgets(household, us_system)  # must not raise

    def test__partial_monthlies_above_annual__no_error(self, us_system):
        # v1 / OpenFisca silently distributes a negative remainder when
        # only some months are explicit and they sum above the annual.
        # We mirror that — no validator rejection here.
        household = {
            "spm_units": {
                "spm_unit_1": {
                    "snap_earned_income": {
                        "2026": 1200,
                        "2026-06": 999,
                        "2026-07": 999,
                    }
                }
            }
        }

        validate_period_budgets(household, us_system)  # must not raise

    def test__all_twelve_months_below_annual__raises_value_error(
        self, us_system
    ):
        # Every month explicit AND sum != annual → v1 raises
        # "Inconsistent input"; we match.
        explicit = {f"2026-{m:02d}": 50 for m in range(1, 13)}
        explicit["2026"] = 1200  # but monthlies sum to $600
        household = {
            "spm_units": {"spm_unit_1": {"snap_earned_income": explicit}}
        }

        with pytest.raises(ValueError) as exc_info:
            validate_period_budgets(household, us_system)

        message = str(exc_info.value)
        assert "Inconsistent input" in message
        assert "snap_earned_income" in message
        assert "2026" in message
        assert "600" in message
        assert "1200" in message

    def test__all_twelve_months_above_annual__raises_value_error(
        self, us_system
    ):
        explicit = {f"2026-{m:02d}": 200 for m in range(1, 13)}
        explicit["2026"] = 1200  # monthlies sum to $2400
        household = {
            "spm_units": {"spm_unit_1": {"snap_earned_income": explicit}}
        }

        with pytest.raises(ValueError):
            validate_period_budgets(household, us_system)

    def test__negative_year_only_input__no_error(self, us_system):
        # Year-only with a negative value — explicit_sum is 0, but v1
        # accepts the shape (some MONTH-defined numeric variables can
        # legitimately be negative). The validator must not reject it.
        household = {
            "spm_units": {
                "spm_unit_1": {"snap_earned_income": {"2026": -1200}}
            }
        }

        validate_period_budgets(household, us_system)  # must not raise

    def test__bool_var_does_not_trigger_budget_check(self, us_system):
        # Budget logic is numeric-only. Passing both year + month bools
        # must not raise even though the "sum" doesn't make sense.
        household = {
            "people": {
                "person_1": {
                    "is_incarcerated": {"2026": True, "2026-06": False}
                }
            }
        }

        validate_period_budgets(household, us_system)  # must not raise

    def test__year_defined_var_skipped(self, us_system):
        # YEAR-defined vars don't have the budget concept.
        household = {
            "people": {"person_1": {"employment_income": {"2026": 31932}}}
        }

        validate_period_budgets(household, us_system)  # must not raise

    def test__unknown_variable_skipped(self, us_system):
        household = {
            "spm_units": {
                "spm_unit_1": {"not_a_variable": {"2026": 100, "2026-01": 200}}
            }
        }

        validate_period_budgets(household, us_system)  # must not raise


# ---------------------------------------------------------------------------
# End-to-end SNAP matrix: post-fix household API matches v1 numerically
# ---------------------------------------------------------------------------


def _wa_household(income_map, output_key):
    """Build a single-person WA SNAP household with a configurable
    ``snap_gross_income`` input map + ``snap`` output request."""
    return {
        "people": {
            "person_1": {
                "age": {"2026": 34},
                "rent": {"2026": 10800},
                # As of policyengine-us 1.815.1, weekly_hours_worked_before_lsr
                # no longer defaults to 40; send it so this adult passes the
                # ABAWD test and the v1-parity numbers below still hold.
                "weekly_hours_worked_before_lsr": {"2026": 40},
            }
        },
        "tax_units": {"tax_unit_1": {"members": ["person_1"]}},
        "spm_units": {
            "spm_unit_1": {
                "members": ["person_1"],
                "snap": {output_key: None},
                "snap_gross_income": dict(income_map),
                "snap_assets": {"2026": 0},
            }
        },
        "households": {
            "household_1": {
                "members": ["person_1"],
                "state_name": {"2026": "WA"},
            }
        },
        "families": {"family_1": {"members": ["person_1"]}},
        "marital_units": {"marital_unit_1": {"members": ["person_1"]}},
    }


# These cases preserve the hosted v1 API's period-normalization contract.
# Annual 2026 amounts use the FY2027 SNAP parameters introduced in
# policyengine-us 2.15.7: $298/month through September and $306/month from
# October. B-O1 totals 9 * $298 + 3 * $306 = $3,600. C-O1 and D-O1 exclude
# January's $298, giving $3,302. Mixed-coherent replaces June's $298 with
# the $24 minimum allotment, giving $3,326.
_SNAP_MATRIX = [
    # (income_map, output_key, expected_snap)
    # Year-only inputs.
    ({"2026": 36000}, "2026", {"2026": 0.0}),
    ({"2026": 36000}, "2026-01", {"2026-01": 0.0}),
    ({"2026": 3600}, "2026", {"2026": 3600.0}),
    ({"2026": 3600}, "2026-01", {"2026-01": 298.0}),
    # Single-month-only inputs (other 11 months default to 0).
    ({"2026-01": 36000}, "2026", {"2026": 3302.0}),
    ({"2026-01": 36000}, "2026-01", {"2026-01": 0.0}),
    ({"2026-01": 3600}, "2026", {"2026": 3302.0}),
    ({"2026-01": 3600}, "2026-01", {"2026-01": 0.0}),
    # Year + same-year month coherent (sum < annual): June pinned to $1800,
    # remainder ($1800/11 ≈ $163.64) distributes to the other 11 months.
    ({"2026": 3600, "2026-06": 1800}, "2026", {"2026": 3326.0}),
]
_SNAP_MATRIX_IDS = [
    "A-O1",
    "A-O2",
    "B-O1",
    "B-O2",
    "C-O1",
    "C-O2",
    "D-O1",
    "D-O2",
    "Mixed-coherent",
]


@pytest.fixture(scope="module")
def us_country():
    return COUNTRIES["us"]


class TestSnapInputOutputMatrix:
    """End-to-end: the post-fix household API matches the hosted v1 API.

    Documents the input/output contract partners can rely on:

    - YEAR-keyed numeric input on a MONTH-defined variable distributes
      across the year (V/12 by default; explicit monthly values consume
      part of the budget and the remainder splits across the unset months).
    - MONTH-keyed input applies to that one month only; other months
      read the engine default.
    - YEAR-keyed output is the engine's sum across the 12 months.
    - MONTH-keyed output is the value for that single month.
    """

    @pytest.mark.parametrize(
        "income_map,output_key,expected_snap",
        _SNAP_MATRIX,
        ids=_SNAP_MATRIX_IDS,
    )
    def test__matches_v1_api_behavior(
        self,
        us_country,
        income_map,
        output_key,
        expected_snap,
    ):
        household = _wa_household(income_map, output_key)

        result = us_country.calculate(
            household=household,
            reform=None,
        )

        snap = result["spm_units"]["spm_unit_1"]["snap"]
        assert snap.keys() == expected_snap.keys()
        # ±$0.05 absorbs cross-version float drift from numpy/pandas; the
        # expected values use the SNAP amounts documented above.
        for k in snap:
            assert snap[k] == pytest.approx(expected_snap[k], abs=0.05)

    def test__user_input_keys_are_echoed_unchanged(self, us_country):
        # Partners send `{"2026": V}` and must get `{"2026": V}` back even
        # though the engine internally sees the 12-month split.
        household = _wa_household({"2026": 31932}, "2026")

        result = us_country.calculate(
            household=household,
            reform=None,
        )

        echoed = result["spm_units"]["spm_unit_1"]["snap_gross_income"]
        assert echoed == {"2026": 31932}

    def test__monthly_input_keys_are_also_echoed_unchanged(self, us_country):
        household = _wa_household({"2026-01": 3000}, "2026-01")

        result = us_country.calculate(
            household=household,
            reform=None,
        )

        echoed = result["spm_units"]["spm_unit_1"]["snap_gross_income"]
        assert echoed == {"2026-01": 3000}
