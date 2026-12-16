import json

import numpy as np
import pytest

from policyengine_core.parameters import Parameter

from tests.fixtures.country import (
    valid_household_requesting_ctc_calculation,
    country_id_us,
    us_household_requesting_income_tax,
    us_household_with_axes,
    us_standard_deduction_reform,
)
from tests.data.uk_households import (
    uk_household_requesting_universal_credit,
    uk_household_requesting_enum_outputs,
    uk_household_requesting_income_tax,
    uk_household_married_requesting_marriage_allowance,
    uk_household_with_axes,
    uk_marriage_allowance_structural_reform,
    uk_personal_allowance_reform,
)
from importlib.metadata import PackageNotFoundError
from policyengine_household_api.api import limiter
from policyengine_household_api.country import (
    COUNTRIES,
    CalculationInputError,
    PolicyEngineCountry,
    get_requested_computations,
)
from policyengine_household_api.constants import COUNTRY_PACKAGE_VERSIONS
from policyengine_household_api.utils.json import get_safe_json


@pytest.fixture(autouse=True)
def reset_rate_limiter():
    # These cases share a client address and exceed 60 requests per minute.
    limiter.reset()


@pytest.fixture(scope="module")
def us_country():
    return COUNTRIES["us"]


class TestCalculateReturnValue:
    def test_calculate_returns_household_result(self, us_country):
        # When the calculate method is called
        result = us_country.calculate(
            household=valid_household_requesting_ctc_calculation,
            reform=None,
        )

        assert isinstance(result, dict)
        assert "people" in result

    def test_calculate_applies_parametric_reform(self):
        # Pins the standard (core-style) builder's reform path: a routing
        # mistake that sends the policy dict to the Simulation constructor
        # (which expects a Reform class there) breaks every US reform
        # request. The value is a string on purpose: the API casts reform
        # values to the parameter's node type.
        country = COUNTRIES["us"]

        baseline = country.calculate(
            household=us_household_requesting_income_tax,
            reform=None,
        )
        reformed = country.calculate(
            household=us_household_requesting_income_tax,
            reform=us_standard_deduction_reform,
        )

        baseline_tax = baseline["tax_units"]["tax_unit"]["income_tax"]["2024"]
        reformed_tax = reformed["tax_units"]["tax_unit"]["income_tax"]["2024"]
        # Raising the standard deduction must reduce income tax.
        assert reformed_tax < baseline_tax

    def test_calculate_supports_axes(self):
        # Pins the standard axes reshaping path shared by US/CA/NG/IL.
        country = COUNTRIES["us"]

        result = country.calculate(
            household=us_household_with_axes,
            reform=None,
        )

        income_tax = result["tax_units"]["tax_unit"]["income_tax"]["2024"]
        assert isinstance(income_tax, list)
        assert len(income_tax) == 3
        assert all(type(value) is float for value in income_tax)
        # Income tax rises with swept employment income.
        assert income_tax[-1] > income_tax[0]

        state_name = result["households"]["household"]["state_name"]["2024"]
        assert state_name == ["CA", "CA", "CA"]


@pytest.fixture(scope="module")
def uk_country():
    # Reuse the instance the endpoints serve instead of building a second
    # UK tax-benefit system; these tests exercise the same object.
    return COUNTRIES["uk"]


class TestCalculateUK:
    """policyengine-uk >= 2.43 exposes a wrapper Simulation that no longer
    accepts a tax_benefit_system argument; these tests pin the alternate
    construction path in PolicyEngineCountry.calculate.
    """

    def test_calculate_returns_universal_credit(self, uk_country):
        # Given a single parent with one child renting in London
        result = uk_country.calculate(
            household=uk_household_requesting_universal_credit,
            reform=None,
        )

        universal_credit = result["benunits"]["benunit"]["universal_credit"][
            "2026"
        ]
        assert isinstance(universal_credit, float)
        assert universal_credit > 0

    def test_calculate_decodes_enum_outputs(self, uk_country):
        # Wrapper-style Simulations return enum results as plain string
        # arrays rather than EnumArray; the response loop must serialize
        # them to the enum's name either way.
        result = uk_country.calculate(
            household=uk_household_requesting_enum_outputs,
            reform=None,
        )

        country = result["households"]["household"]["country"]["2026"]
        assert country == "ENGLAND"

    def test_calculate_applies_parametric_reform(self, uk_country):
        baseline = uk_country.calculate(
            household=uk_household_requesting_income_tax,
            reform=None,
        )
        reformed = uk_country.calculate(
            household=uk_household_requesting_income_tax,
            reform=uk_personal_allowance_reform,
        )

        baseline_tax = baseline["people"]["parent"]["income_tax"]["2026"]
        reformed_tax = reformed["people"]["parent"]["income_tax"]["2026"]
        # Raising the personal allowance above this person's employment
        # income must reduce their income tax to zero.
        assert baseline_tax > 0
        assert reformed_tax == 0

    def test_calculate_applies_structural_trigger_reform(self, uk_country):
        # The wrapper creates structural reforms from parameter values
        # during construction, so the reform must be applied before that
        # point (Scenario with applied_before_data_load=True). If it is
        # applied late — the wrapper's default for `reform=` — the
        # parameter changes but the structural reform never activates and
        # this household gets baseline (zero) marriage allowance.
        baseline = uk_country.calculate(
            household=uk_household_married_requesting_marriage_allowance,
            reform=None,
        )
        reformed = uk_country.calculate(
            household=uk_household_married_requesting_marriage_allowance,
            reform=uk_marriage_allowance_structural_reform,
        )

        baseline_ma = baseline["people"]["earner"]["marriage_allowance"][
            "2026"
        ]
        reformed_ma = reformed["people"]["earner"]["marriage_allowance"][
            "2026"
        ]
        assert baseline_ma == 0
        assert reformed_ma > 0

    def test_uk_package_exposes_scenario_interface(self, uk_country):
        # _build_simulation_uk resolves Scenario per request; if a future
        # policyengine-uk moves or renames it (or drops from_reform /
        # applied_before_data_load), UK reform requests would 500 at
        # runtime with a raw AttributeError — and the deployed smoke
        # tests send no policy, so deploy gates wouldn't notice. Pin the
        # interface here so a version bump fails in CI instead.
        scenario_cls = uk_country.country_package.Scenario
        scenario = scenario_cls.from_reform(
            {
                "gov.hmrc.income_tax.allowances.personal_allowance.amount": {
                    "2026-01-01.2026-12-31": 15_000.0,
                }
            }
        )
        scenario.applied_before_data_load = True
        assert scenario.applied_before_data_load is True

    def test_calculate_supports_axes(self, uk_country):
        result = uk_country.calculate(
            household=uk_household_with_axes,
            reform=None,
        )

        universal_credit = result["benunits"]["benunit"]["universal_credit"][
            "2026"
        ]
        assert isinstance(universal_credit, list)
        assert len(universal_credit) == 3
        # Universal Credit tapers away as swept employment income rises.
        assert universal_credit[0] > universal_credit[-1]

        # Both paths return enum names. The UK wrapper already decoded them.
        country = result["households"]["household"]["country"]["2026"]
        assert country == ["ENGLAND", "ENGLAND", "ENGLAND"]


class TestCastReformValue:
    @staticmethod
    def _parameter(values: dict) -> Parameter:
        return Parameter("test.parameter", data={"values": values})

    def test_numeric_strings_cast_to_float(self):
        parameter = self._parameter({"2020-01-01": 100})

        cast = PolicyEngineCountry._cast_reform_value(parameter, "30000")

        assert cast == 30_000.0
        assert isinstance(cast, float)

    @pytest.mark.parametrize(
        "value,expected",
        [
            (True, True),
            (False, False),
            ("true", True),
            ("false", False),
            ("1", True),
            ("0", False),
            (1, True),
            (0, False),
            (1.0, True),
            (0.0, False),
        ],
    )
    def test_boolean_values_cast_explicitly(self, value, expected):
        parameter = self._parameter({"2020-01-01": False})

        assert (
            PolicyEngineCountry._cast_reform_value(parameter, value)
            is expected
        )

    @pytest.mark.parametrize(
        "value",
        [
            "garbage",
            # Deliberately rejected: the pre-rewrite casting accepted
            # these by accident (strings via float-then-bool, None
            # coercing to False, any nonzero number via bool()); they
            # are ambiguous as booleans and now raise instead of
            # silently coercing. Only 0 and 1 are accepted as numbers.
            "2",
            "1.0",
            None,
            2,
            -3,
            2.5,
        ],
    )
    def test_unrecognized_boolean_values_raise(self, value):
        parameter = self._parameter({"2020-01-01": False})

        with pytest.raises(ValueError, match="as a boolean"):
            PolicyEngineCountry._cast_reform_value(parameter, value)

    def test_type_comes_from_most_recent_non_null_value(self):
        # values_list is ordered newest-first; a null placeholder at
        # either end carries no type information and must be skipped.
        parameter = self._parameter({"2015-01-01": None, "2020-01-01": 0.25})

        assert PolicyEngineCountry._cast_reform_value(parameter, "0.3") == 0.3


class TestPolicyEngineBundle:
    def test_country_exposes_policyengine_bundle(self, us_country):
        assert us_country.policyengine_bundle == {
            "model_version": COUNTRY_PACKAGE_VERSIONS[country_id_us],
            "data_version": None,
            "dataset": None,
        }
        assert (
            us_country.metadata["result"]["version"]
            == COUNTRY_PACKAGE_VERSIONS[country_id_us]
        )


def test_country_package_versions_falls_back_per_package(monkeypatch):
    from policyengine_household_api import constants

    def _fake_version(package_name: str) -> str:
        if package_name == "policyengine_us":
            return "1.602.0"
        raise PackageNotFoundError(package_name)

    monkeypatch.setattr(constants, "version", _fake_version)

    versions = {}
    for country, package_name in zip(
        constants.COUNTRIES, constants.COUNTRY_PACKAGE_NAMES
    ):
        try:
            versions[country] = constants.version(package_name)
        except Exception:
            versions[country] = "0.0.0"

    assert versions["us"] == "1.602.0"
    assert versions["uk"] == "0.0.0"


@pytest.mark.parametrize(
    "value,expected",
    [
        (float("nan"), "null"),
        (np.float32(1.25), "1.25"),
        (np.int64(7), "7"),
        ((np.float32("nan"), np.int64(7), float("inf")), '[null, 7, ".inf"]'),
    ],
)
def test_get_safe_json_preserves_parameter_values(value, expected):
    assert json.dumps(get_safe_json(value), allow_nan=False) == expected


@pytest.mark.parametrize("key", ["/", "*", "?", "[", ""])
@pytest.mark.parametrize("key_index", [1, 2, 3])
def test_requested_computations_preserve_literal_keys(key, key_index):
    path = ["people", "person", "age", "2024"]
    path[key_index] = key
    entity_plural, entity_id, variable, period = path
    household = {entity_plural: {entity_id: {variable: {period: None}}}}

    assert get_requested_computations(household) == [tuple(path)]


@pytest.mark.parametrize("entity_id", ["a/b", ""])
def test_calculate_accepts_literal_entity_ids(client, entity_id):
    response = client.post(
        "/us/calculate",
        json={"household": {"people": {entity_id: {"age": {"2024": None}}}}},
    )

    assert response.status_code == 200
    assert response.json["result"]["people"][entity_id]["age"]["2024"] == 40


@pytest.mark.parametrize("route", ["/us/calculate", "/us/calculate_demo"])
@pytest.mark.parametrize("body", ["[1]", "{"])
def test_calculate_requires_json_object(client, route, body):
    response = client.post(route, data=body, content_type="application/json")

    assert response.status_code == 400
    assert response.json == {
        "status": "error",
        "message": "Request body must be a JSON object",
    }


@pytest.mark.parametrize("field", ["household", "policy"])
@pytest.mark.parametrize("value", [[], None])
def test_calculate_rejects_non_object_fields(client, field, value):
    payload = {"household": {"people": {"p": {}}}}
    payload[field] = value

    response = client.post("/us/calculate", json=payload)

    assert response.status_code == 400
    assert response.json == {
        "status": "error",
        "message": f"'{field}' must be a JSON object",
    }


@pytest.mark.parametrize("with_axes", [False, True])
def test_calculate_serializes_nonfinite_results(client, with_axes):
    household = {
        "people": {
            "p": {
                "employment_income": {"2024": 1e40},
                "market_income": {"2024": None},
                "count_days_postpartum": {"2024": None},
            }
        }
    }
    if with_axes:
        household["axes"] = [
            [
                {
                    "name": "under_60_days_postpartum",
                    "period": "2024",
                    "count": 2,
                    "min": 0,
                    "max": 1,
                }
            ]
        ]

    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 200
    json.dumps(response.json, allow_nan=False)
    person = response.json["result"]["people"]["p"]
    assert person["market_income"]["2024"] == (
        [None, None] if with_axes else None
    )
    assert person["count_days_postpartum"]["2024"] == (
        ["Infinity", 0.0] if with_axes else "Infinity"
    )


def test_calculate_axes_preserve_string_results(
    client, us_country, monkeypatch
):
    monkeypatch.setattr(
        us_country.country_package.Simulation,
        "calculate",
        lambda *_: np.array(["p-low", "q-low", "p-high", "q-high"]),
    )
    variable = "social_security_retirement_worker_id"
    household = {
        "people": {
            "p": {variable: {"2024": None}},
            "q": {variable: {"2024": None}},
        },
        "axes": [
            [
                {
                    "name": "age",
                    "period": "2024",
                    "count": 2,
                    "min": 30,
                    "max": 31,
                }
            ]
        ],
    }

    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 200
    people = response.json["result"]["people"]
    assert people["p"][variable]["2024"] == ["p-low", "p-high"]
    assert people["q"][variable]["2024"] == ["q-low", "q-high"]


def test_calculate_axes_account_for_implicitly_added_group(client):
    response = client.post(
        "/us/calculate",
        json={
            "household": {
                "people": {
                    "p": {"age": {"2024": 40}},
                    "q": {"employment_income": {"2024": 32}},
                },
                "tax_units": {
                    "unit": {
                        "members": ["p"],
                        "adjusted_gross_income": {"2024": None},
                    },
                },
                "axes": [
                    [
                        {
                            "name": "employment_income",
                            "period": "2024",
                            "count": 2,
                            "min": 100,
                            "max": 200,
                        }
                    ]
                ],
            },
        },
    )

    assert response.status_code == 200
    tax_unit = response.json["result"]["tax_units"]["unit"]
    assert tax_unit["adjusted_gross_income"]["2024"] == [100.0, 200.0]


@pytest.mark.parametrize("count", [None, 2, 2.0, "2"])
def test_calculate_serializes_dates_and_accepts_flat_axis(client, count):
    variable = "ri_pregnancy_end_date"
    household = {
        "people": {"p": {variable: {"2024": None}, "age": {"2024": None}}}
    }
    if count is not None:
        household["axes"] = [
            {
                "name": "age",
                "period": "2024",
                "count": count,
                "min": 30,
                "max": 31,
            }
        ]

    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 200
    result = response.json["result"]
    person = result["people"]["p"]
    if count is not None:
        assert result["axes"] == household["axes"]
        assert type(result["axes"][0]["count"]) is type(count)
        assert person["age"]["2024"] == [30.0, 31.0]
        assert person[variable]["2024"] == ["1970-01-01", "1970-01-01"]
    else:
        assert person[variable]["2024"] == "1970-01-01"


def test_calculate_limits_total_axis_points(client, us_country, monkeypatch):
    monkeypatch.setattr(
        us_country,
        "_build_simulation",
        lambda *_: pytest.fail(
            "Axis size should be checked before simulation"
        ),
    )
    household = {
        "people": {"p": {"age": {"2024": None}}},
        "axes": [
            [
                {
                    "name": "age",
                    "period": "2024",
                    "count": 100,
                    "min": 30,
                    "max": 31,
                }
            ],
            [
                {
                    "name": "age",
                    "period": "2024",
                    "count": 100,
                    "min": 30,
                    "max": 31,
                }
            ],
            [
                {
                    "name": "age",
                    "period": "2024",
                    "count": 2,
                    "min": 30,
                    "max": 31,
                }
            ],
        ],
    }

    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 400
    assert response.json["status"] == "error"
    assert "at most 10000 scan points" in response.json["message"]


def test_calculate_rejects_conflicting_parallel_counts(client):
    axis = {"name": "age", "period": "2024", "count": 2, "min": 30, "max": 31}
    response = client.post(
        "/us/calculate",
        json={
            "household": {
                "people": {"p": {"age": {"2024": None}}},
                "axes": [[axis, dict(axis, count=4)]],
            },
        },
    )

    assert response.status_code == 400
    assert response.json == {
        "status": "error",
        "message": "Parallel axes in 'axes[0]' must have the same count",
    }


AGE_AXIS = {"name": "age", "period": "2024", "count": 2, "min": 30, "max": 31}
DEPRECATED_AXIS = dict(AGE_AXIS, name="medical_out_of_pocket_expenses")


@pytest.mark.parametrize("second_person", [False, True])
def test_calculate_checks_index_before_expanding_axes(client, second_person):
    household = {
        "people": {"p": {"age": {"2024": None}}},
        "axes": [AGE_AXIS, dict(AGE_AXIS, index=1, count=1, min=40, max=40)],
    }
    if second_person:
        household["people"]["q"] = {"age": {"2024": None}}

    response = client.post("/us/calculate", json={"household": household})

    if second_person:
        assert response.status_code == 200
        people = response.json["result"]["people"]
        assert people["p"]["age"]["2024"] == [30, 31]
        assert people["q"]["age"]["2024"] == [40, 40]
    else:
        assert response.status_code == 400
        assert response.json["status"] == "error"
        assert "'axes[1].index'" in response.json["message"]


def test_calculate_reports_original_nested_axis_index(client):
    household = {
        "people": {"p": {"age": {"2024": None}}},
        "axes": [DEPRECATED_AXIS, [DEPRECATED_AXIS, dict(AGE_AXIS, index=-1)]],
    }

    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 400
    assert response.json["status"] == "error"
    assert "'axes[1][1].index'" in response.json["message"]


@pytest.mark.parametrize(
    "axes,policy,field",
    [
        ([DEPRECATED_AXIS, dict(AGE_AXIS, count=101)], {}, "axes[1].count"),
        (
            [DEPRECATED_AXIS, [DEPRECATED_AXIS, dict(AGE_AXIS, count=101)]],
            {},
            "axes[1][1].count",
        ),
        ([dict(AGE_AXIS, count=101)], [], "axes[0].count"),
    ],
)
def test_calculate_reports_original_count_before_policy_errors(
    client, axes, policy, field
):
    household = {"people": {"p": {"age": {"2024": None}}}, "axes": axes}

    response = client.post(
        "/us/calculate", json={"household": household, "policy": policy}
    )

    assert response.status_code == 400
    assert response.json == {
        "status": "error",
        "message": f"'{field}' must be between 1 and 100; got 101",
    }


@pytest.mark.parametrize(
    "person,count",
    [
        ({"age": {"bogus": None}}, 101),
        ({"unknown_variable": {"2024": None}}, 101),
        ({"age": {"2024": None}}, "-1"),
        ({"age": {"2024": None}}, "+101"),
    ],
)
def test_calculate_reports_axis_count_range_first(client, person, count):
    household = {
        "people": {"p": person},
        "axes": [dict(AGE_AXIS, count=count)],
    }

    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 400
    assert response.json == {
        "status": "error",
        "message": (
            f"'axes[0].count' must be between 1 and 100; got {int(count)}"
        ),
    }


@pytest.mark.parametrize(
    "tax_unit", [None, {"members": None}, {"members": [{}]}]
)
def test_malformed_singular_group_preserves_policy_error(client, tax_unit):
    household = {
        "people": {"p": {}},
        "tax_unit": tax_unit,
        "axes": [
            dict(AGE_AXIS, name="adjusted_gross_income", min=100, max=200)
        ],
    }

    response = client.post(
        "/us/calculate", json={"household": household, "policy": []}
    )

    assert response.status_code == 400
    assert response.json == {
        "status": "error",
        "message": "'policy' must be a JSON object",
    }


def test_calculate_rejects_parallel_axes_on_different_entities(client):
    income = dict(
        AGE_AXIS, name="adjusted_gross_income", count="2", min=100, max=200
    )
    household = {
        "people": {"p": {"age": {"2024": None}}, "q": {"age": {"2024": None}}},
        "tax_units": {"unit": {"members": ["p", "q"]}},
        "axes": [[income, dict(AGE_AXIS, count="2")]],
    }

    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 400
    assert response.json == {
        "status": "error",
        "message": "Parallel axes in 'axes[0]' must have the same entity type",
    }


@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("alias", [False, True])
def test_calculate_rejects_duplicate_axis_targets(client, parallel, alias):
    second = dict(AGE_AXIS, min=40, max=41)
    if alias:
        second.update(period="year:2024", index=0)
    axes = [AGE_AXIS, second]
    household = {
        "people": {"p": {"age": {"2024": None}}},
        "axes": [axes] if parallel else axes,
    }

    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 400
    assert response.json["status"] == "error"
    assert "Duplicate axis target" in response.json["message"]
    assert "age" in response.json["message"]


@pytest.mark.parametrize("parallel", [False, True])
def test_calculate_scans_distinct_person_indices(client, parallel):
    axes = [AGE_AXIS, dict(AGE_AXIS, index=1, min=40, max=41)]
    household = {
        "people": {"p": {"age": {"2024": None}}, "q": {"age": {"2024": None}}},
        "axes": [axes] if parallel else axes,
    }

    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 200
    people = response.json["result"]["people"]
    assert people["p"]["age"]["2024"] == (
        [30, 31] if parallel else [30, 31, 30, 31]
    )
    assert people["q"]["age"]["2024"] == (
        [40, 41] if parallel else [40, 40, 41, 41]
    )


@pytest.mark.parametrize("with_other_input", [False, True])
def test_calculate_normalizes_only_the_engine_axis_period(
    client, with_other_input
):
    household = {
        "people": {"p": {"age": {"2024": None}}},
        "axes": [dict(AGE_AXIS, period="year:2024")],
    }
    if with_other_input:
        household["people"]["q"] = {"age": {"2024": 50}}

    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 200
    result = response.json["result"]
    assert result["axes"] == household["axes"]
    assert result["people"]["p"]["age"]["2024"] == [30, 31]
    if with_other_input:
        assert result["people"]["q"]["age"]["2024"] == 50


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    "period", ["not-a-period", None, "ETERNITY", 0, "0001"]
)
def test_calculate_rejects_invalid_axis_period(client, period, nested):
    axis = dict(AGE_AXIS, period=period)
    household = {
        "people": {"p": {"age": {"2024": None}}},
        "axes": [[axis]] if nested else [axis],
    }

    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 400
    assert response.json["status"] == "error"
    path = "axes[0][0]" if nested else "axes[0]"
    assert f"'{path}.period'" in response.json["message"]


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("field", ["min", "max"])
@pytest.mark.parametrize("value", [None, "30", True, float("inf")])
def test_calculate_requires_finite_axis_bounds(client, nested, field, value):
    axis = AGE_AXIS.copy()
    if value is None:
        del axis[field]
    else:
        axis[field] = value
    household = {
        "people": {"p": {"age": {"2024": None}}},
        "axes": [[axis]] if nested else [axis],
    }

    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 400
    assert response.json["status"] == "error"
    assert f".{field}" in response.json["message"]
    assert "finite number" in response.json["message"]


def test_calculate_rejects_fractional_count_for_all_callers(
    client, us_country
):
    household = {
        "people": {"p": {"age": {"2024": None}}},
        "axes": [dict(AGE_AXIS, count=2.5)],
    }

    with pytest.raises(CalculationInputError) as error:
        us_country.calculate(household)
    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 400
    assert response.json == {"status": "error", "message": str(error.value)}
    assert "'axes[0].count' must be an integer" in str(error.value)


@pytest.mark.parametrize("with_axes", [False, True])
@pytest.mark.parametrize("period", ["2024-01-01", "year:2024:2"])
def test_calculate_rejects_incompatible_output_period(
    client, with_axes, period
):
    household = {"people": {"p": {"age": {period: None}}}}
    if with_axes:
        household["axes"] = [
            [
                {
                    "name": "age",
                    "period": "2024",
                    "count": 2,
                    "min": 30,
                    "max": 31,
                }
            ]
        ]

    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 400
    assert response.json["status"] == "error"
    assert f"`{period}` is incompatible with `age`" in response.json["message"]


def test_calculate_allows_monthly_output_for_annual_variable(client):
    response = client.post(
        "/us/calculate",
        json={"household": {"people": {"p": {"age": {"2024-01": None}}}}},
    )

    assert response.status_code == 200
    assert response.json["result"]["people"]["p"]["age"]["2024-01"] == (
        pytest.approx(40 / 12)
    )


def test_calculate_reports_malformed_period_key(client):
    response = client.post(
        "/us/calculate",
        json={"household": {"people": {"p": {"age": {"bogus": None}}}}},
    )

    assert response.status_code == 400
    assert response.json == {
        "status": "error",
        "message": (
            "Invalid period key `bogus` for `age` on `people/p`. "
            'Expected a year (e.g. "2026") or a month (e.g. "2026-01").'
        ),
    }


@pytest.mark.parametrize("size", [0, -1])
def test_calculate_rejects_nonpositive_period_size(client, size):
    period = f"year:2024:{size}"
    response = client.post(
        "/us/calculate",
        json={"household": {"people": {"p": {"monthly_age": {period: None}}}}},
    )

    assert response.status_code == 400
    assert response.json == {
        "status": "error",
        "message": (
            f"Invalid period key `{period}` for `monthly_age` on `people/p`. "
            'Expected a year (e.g. "2026") or a month (e.g. "2026-01") '
            "with a positive duration."
        ),
    }


def test_calculate_reports_a_missing_prerequisite(client):
    response = client.post(
        "/us/calculate",
        json={
            "household": {
                "people": {"p": {"relative_wage_change": {"2024": None}}},
            },
        },
    )

    assert response.status_code == 400
    assert response.json == {
        "status": "error",
        "message": (
            "`relative_wage_change` requires "
            "`labor_supply_behavioral_response` to be requested first."
        ),
    }


def test_core_missing_prerequisite_message(us_country):
    _, simulation = us_country._build_simulation({"people": {"p": {}}}, None)

    with pytest.raises(ValueError) as error:
        simulation.calculate("relative_wage_change", "2024")

    assert str(error.value).startswith(
        "Variable relative_wage_change requires "
        "labor_supply_behavioral_response to be requested first."
    )


@pytest.mark.parametrize("with_axes", [False, True])
@pytest.mark.parametrize("status", [400, 500])
def test_calculate_discards_partial_results(
    client, us_country, monkeypatch, with_axes, status
):
    household = {
        "people": {
            "p": {
                "age": {"2024": None},
                "relative_wage_change": {"2024": None},
                "medical_out_of_pocket_expenses": {"2024": 0},
            }
        },
    }
    if with_axes:
        household["axes"] = [AGE_AXIS]

    simulation = us_country.country_package.Simulation
    calculate = simulation.calculate
    completed = []

    def calculate_output(self, variable_name, *args, **kwargs):
        if status == 500 and variable_name == "relative_wage_change":
            raise ValueError("Unexpected calculation failure")
        result = calculate(self, variable_name, *args, **kwargs)
        completed.append(variable_name)
        return result

    monkeypatch.setattr(simulation, "calculate", calculate_output)
    response = client.post("/us/calculate", json={"household": household})

    assert "age" in completed
    assert response.status_code == status
    assert response.json["status"] == "error"
    assert {"result", "warnings", "policyengine_bundle"}.isdisjoint(
        response.json
    )
    if status == 400:
        assert "labor_supply_behavioral_response" in response.json["message"]
    else:
        assert "Unexpected calculation failure" in response.json["message"]


def test_calculate_reports_unexpected_result_errors(
    client, us_country, monkeypatch
):
    def raise_calculation_error(*args):
        raise ValueError("Unexpected calculation failure")

    monkeypatch.setattr(
        us_country.country_package.Simulation,
        "calculate",
        raise_calculation_error,
    )
    response = client.post(
        "/us/calculate",
        json={"household": {"people": {"p": {"age": {"2024": None}}}}},
    )

    assert response.status_code == 500
    assert response.json["status"] == "error"
    assert "Unexpected calculation failure" in response.json["message"]


@pytest.mark.parametrize("value", ["sum(1, axis=3)", "0012"])
def test_calculate_rejects_invalid_numeric_expression(client, value):
    household = {
        "people": {"p": {}},
        "spm_units": {
            "s": {
                "members": ["p"],
                "snap_earned_income": {"2026-01": value},
            }
        },
    }

    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 400
    assert response.json == {
        "status": "error",
        "message": (
            "Invalid numeric expression for "
            "`household.spm_units.s.snap_earned_income.2026-01`."
        ),
    }


@pytest.mark.parametrize("value", ["12", "12.5", "-3"])
def test_calculate_accepts_numeric_strings(client, value):
    household = {
        "people": {"p": {}},
        "spm_units": {
            "s": {
                "members": ["p"],
                "snap_earned_income": {"2026-01": value},
            }
        },
    }

    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 200
    assert response.json["result"] == household


def test_calculate_reports_unexpected_validation_errors(client, monkeypatch):
    def fail_validation(*args):
        raise RuntimeError("Unexpected validation failure")

    monkeypatch.setattr(
        "policyengine_household_api.endpoints.household.validate_numeric_input_strings",
        fail_validation,
    )
    response = client.post(
        "/us/calculate",
        json={"household": {"people": {"p": {"age": {"2024": None}}}}},
    )

    assert response.status_code == 500
    assert response.json == {
        "status": "error",
        "message": (
            "Error calculating household under policy: "
            "Unexpected validation failure"
        ),
    }


@pytest.mark.parametrize(
    "values,period",
    [
        ({"2026": 10**400}, "2026"),
        ({"2026": 1200, "2026-01": 10**400}, "2026-01"),
    ],
)
def test_calculate_rejects_integer_overflow(client, values, period):
    household = {
        "people": {"p": {}},
        "spm_units": {"s": {"members": ["p"], "snap_earned_income": values}},
    }

    response = client.post("/us/calculate", json={"household": household})

    assert response.status_code == 400
    assert response.json == {
        "status": "error",
        "message": (
            f"`household.spm_units.s.snap_earned_income.{period}` "
            "must be a finite number."
        ),
    }


@pytest.mark.parametrize(
    "value",
    [
        "1e400",
        "-1e400",
        "NaN",
        '"Infinity"',
        '"1e400"',
        '"1e400 + 0"',
        '"sqrt(-1)"',
    ],
)
def test_calculate_rejects_nonfinite_inputs(client, value):
    response = client.post(
        "/us/calculate",
        data=(
            '{"household":{"people":{"p":{"employment_income":{"2024":'
            + value
            + "}}}}}"
        ),
        content_type="application/json",
    )

    assert response.status_code == 400
    assert response.json == {
        "status": "error",
        "message": (
            "`household.people.p.employment_income.2024` "
            "must be a finite number."
        ),
    }
    json.dumps(response.json, allow_nan=False)


def test_calculate_rejects_nonfinite_axis_count(client):
    response = client.post(
        "/us/calculate",
        json={
            "household": {
                "people": {"p": {"age": {"2024": None}}},
                "axes": [[{"name": "age", "count": float("inf")}]],
            },
        },
    )

    assert response.status_code == 400
    assert response.json["status"] == "error"
    assert "`household.axes.0.0.count`" in response.json["message"]


@pytest.mark.parametrize("value", [float("inf"), "Infinity", "NaN", 10**400])
def test_calculate_rejects_nonfinite_policy_value(client, value):
    parameter_name, changes = next(iter(us_standard_deduction_reform.items()))
    period = next(iter(changes))
    response = client.post(
        "/us/calculate",
        json={
            "household": {"people": {"p": {"age": {"2024": None}}}},
            "policy": {parameter_name: {period: value}},
        },
    )

    assert response.status_code == 400
    assert response.json["status"] == "error"
    assert parameter_name in response.json["message"]
    assert "must be a finite number" in response.json["message"]


def test_calculate_reports_other_policy_cast_failures_as_500(client):
    parameter_name, changes = next(iter(us_standard_deduction_reform.items()))
    period = next(iter(changes))
    response = client.post(
        "/us/calculate",
        json={
            "household": {"people": {"p": {"age": {"2024": None}}}},
            "policy": {parameter_name: {period: "not-a-number"}},
        },
    )

    assert response.status_code == 500
    assert response.json["status"] == "error"
    assert "not-a-number" in response.json["message"]
