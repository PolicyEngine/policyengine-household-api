"""How /calculate reads period keys, number values and scans.

Each case is one of the answers agreed in issue #1720. A request that is
refused today may be refused with a clearer error; one that returns 200 today
and will be refused later still returns 200, with a warning.
"""

import json

import pytest

from policyengine_household_api.api import limiter
from policyengine_household_api.country import COUNTRIES
from policyengine_household_common.config_loader import get_config_value

MONTHS = [f"2026-{month:02d}" for month in range(1, 13)]
HEADERS = {
    "Authorization": f"Bearer {get_config_value('auth.auth0.test_token')}",
}
INCOME = ("spm_units", "unit", "snap_earned_income")
WAGES = ("people", "adult", "employment_income")
PREGNANCY_MONTH = ("people", "adult", "current_pregnancy_month")
VEHICLES = ("households", "unit", "household_vehicles_owned")
LATER = "will be refused in a later release"


@pytest.fixture(autouse=True)
def _no_rate_limits(monkeypatch):
    # The cases below send more requests than one caller may in a minute.
    monkeypatch.setattr(limiter, "enabled", False)


def _household(*inputs, people=("adult",)):
    household = {
        "people": {person: {"age": {"2026": 34}} for person in people},
        **{
            plural: {"unit": {"members": list(people)}}
            for plural in (
                "tax_units",
                "spm_units",
                "households",
                "families",
                "marital_units",
            )
        },
    }
    household["households"]["unit"]["state_name"] = {"2026": "WA"}
    for (plural, entity_id, variable), values in inputs:
        household[plural][entity_id].setdefault(variable, {}).update(values)
    return household


def _post(client, household, **body):
    return client.post(
        "/us/calculate",
        json={"household": household, **body},
        headers=HEADERS,
    )


def _values(client, *inputs, read, **household_options):
    """Return what each period in ``read`` reads for its variable."""
    household = _household(*inputs, **household_options)
    for (plural, entity_id, variable), periods in read:
        values = household[plural][entity_id].setdefault(variable, {})
        values.update(dict.fromkeys(periods))
    response = _post(client, household)
    assert response.status_code == 200, response.get_data(as_text=True)
    result = response.get_json()["result"]
    return [
        [result[plural][entity_id][variable][period] for period in periods]
        for (plural, entity_id, variable), periods in read
    ]


def _refusal(response):
    assert response.status_code == 400, response.get_data(as_text=True)
    assert response.mimetype == "application/json"
    return response.get_json()["message"]


class TestPeriodSpellings:
    @pytest.mark.parametrize("key", ["2026", "year:2026"])
    def test__yearly_amount__is_shared_across_months(self, client, key):
        output = "2026" if key != "2026" else "year:2026"
        assert _values(
            client,
            (INCOME, {key: 31932}),
            read=[(INCOME, ["2026-01", output])],
        ) == [[2661.0, 31932.0]]

    def test__two_people_spelling_a_year_differently__keep_their_income(
        self, client
    ):
        second = ("people", "child", "employment_income")

        assert _values(
            client,
            (WAGES, {"2026": 50000}),
            (second, {"year:2026": 30000}),
            read=[(WAGES, ["2026-01"]), (second, ["2026-01"])],
            people=("adult", "child"),
        ) == [
            [pytest.approx(50000 / 12)],
            [2500.0],
        ]

    @pytest.mark.parametrize("month_key", ["2026-1", "month:2026-01"])
    def test__month_in_another_spelling__overrides_the_year(
        self, client, month_key
    ):
        receives_snap = ("spm_units", "unit", "receives_snap")

        assert _values(
            client,
            (receives_snap, {"2026": True, month_key: False}),
            read=[(receives_snap, ["2026-01", "2026-02"])],
        ) == [[False, True]]

    def test__different_values_for_one_period__warn(self, client):
        response = _post(
            client,
            _household((INCOME, {"2026-01": 100, "month:2026-01": 200})),
        )

        assert response.status_code == 200
        [warning] = response.get_json()["warnings"]
        assert "`2026-01`" in warning
        assert "`month:2026-01`" in warning
        assert LATER in warning

    def test__one_value_under_two_spellings__does_not_warn(self, client):
        response = _post(
            client,
            _household((INCOME, {"2026-01": 100, "month:2026-01": "100"})),
        )

        assert response.status_code == 200
        assert "warnings" not in response.get_json()


class TestYearlyValuesOnMonthlyVariables:
    def test__number_text__is_an_annual_total(self, client):
        assert _values(
            client,
            (INCOME, {"2026": "1200", "2026-06": "600"}),
            read=[(INCOME, ["2026-01", "2026-07", "year:2026"])],
        ) == [
            [
                pytest.approx(600 / 11),
                pytest.approx(600 / 11),
                pytest.approx(1200),
            ]
        ]

    def test__stock__is_copied_to_every_month(self, client):
        assert _values(
            client,
            (PREGNANCY_MONTH, {"2026": 5}),
            read=[(PREGNANCY_MONTH, MONTHS)],
        ) == [[5] * 12]

    def test__stock_month__overrides_that_month_only(self, client):
        assert _values(
            client,
            (PREGNANCY_MONTH, {"2026": 5, "2026-06": 7}),
            read=[(PREGNANCY_MONTH, ["2026-05", "2026-07"])],
        ) == [[5, 5]]

    def test__variable_with_its_own_yearly_rule__keeps_that_rule(self, client):
        variable = "sc_tanf_other_real_estate_equity_override"
        owner = COUNTRIES["us"].tax_benefit_system.variables[variable].entity
        [entity_id] = _household()[owner.plural]
        override = (owner.plural, entity_id, variable)

        assert _values(
            client,
            (override, {"2026": 1200}),
            read=[(override, ["2026-01", "2026-12"])],
        ) == [[1200.0, 1200.0]]

    def test__months_equal_to_the_year_in_decimal__are_accepted(self, client):
        months = {**dict.fromkeys(MONTHS, 0), "2026-01": 0.1, "2026-02": 0.2}

        assert _values(
            client,
            (INCOME, {"2026": 0.3, **months}),
            read=[(INCOME, ["year:2026"])],
        ) == [[pytest.approx(0.3)]]

    def test__months_rounded_to_the_cent__are_accepted(self, client):
        response = _post(
            client,
            _household(
                (INCOME, {"2026": 1000, **dict.fromkeys(MONTHS, 83.33)})
            ),
        )

        assert response.status_code == 200

    def test__months_seven_cents_away__are_refused(self, client):
        months = {**dict.fromkeys(MONTHS, 100), "2026-01": 100.07}

        message = _refusal(
            _post(client, _household((INCOME, {"2026": 1200, **months})))
        )

        assert "Inconsistent input" in message


class TestInputsRefusedLater:
    @pytest.mark.parametrize(
        ("slot", "values", "reason"),
        [
            (WAGES, {"2026-01": 4000}, "calendar year"),
            (WAGES, {"2026-03": 4000}, "calendar year"),
            (WAGES, {"year:2025-10": 1000}, "calendar year"),
            (WAGES, {"year:2026:2": 1000}, "calendar year"),
            (INCOME, {"year:2025-10": 1000}, "calendar month"),
            (WAGES, {"2026": True}, "true or false"),
            (WAGES, {"2026": 1e40}, "too large"),
            (WAGES, {"2026": "Infinity"}, "too large"),
            (VEHICLES, {"2026": 2.5}, "whole number"),
        ],
    )
    def test__input__still_calculates_with_a_warning(
        self, client, slot, values, reason
    ):
        response = _post(client, _household((slot, values)))

        assert response.status_code == 200
        [warning] = response.get_json()["warnings"]
        assert "/".join(slot) in warning
        assert reason in warning
        assert LATER in warning

    @pytest.mark.parametrize(
        "period", ["year:2025-10", "year:2026:2", "2026-01-05"]
    )
    def test__output_a_yearly_variable_cannot_give__warns(
        self, client, period
    ):
        response = _post(client, _household((WAGES, {period: None})))

        assert response.status_code == 200
        assert any(
            LATER in warning and period in warning
            for warning in response.get_json()["warnings"]
        )

    def test__fiscal_year_of_a_monthly_variable__does_not_warn(self, client):
        snap = ("spm_units", "unit", "snap")

        response = _post(client, _household((snap, {"year:2025-10": None})))

        assert response.status_code == 200
        assert "warnings" not in response.get_json()


class TestRefusedInputs:
    @pytest.mark.parametrize("value", [2147483648, "2147483648", 3e9])
    def test__integer_out_of_range__returns_400(self, client, value):
        message = _refusal(
            _post(client, _household((VEHICLES, {"2026": value})))
        )

        assert "households/unit/household_vehicles_owned/2026" in message

    def test__list_for_a_number__returns_400(self, client):
        message = _refusal(_post(client, _household((WAGES, {"2026": [1]}))))

        assert "people/adult/employment_income/2026" in message

    def test__variable_on_another_entity__returns_400(self, client):
        misplaced = ("people", "adult", "snap_earned_income")

        message = _refusal(_post(client, _household((misplaced, {"2026": 1}))))

        assert "`snap_earned_income`" in message
        assert "`spm_units`" in message

    @pytest.mark.parametrize("key", ["2026-01-05", "ETERNITY"])
    def test__period_the_model_cannot_store__returns_400(self, client, key):
        assert key in _refusal(_post(client, _household((WAGES, {key: 1}))))

    @pytest.mark.parametrize(
        "policy",
        [
            {"gov.no_such": {"2026-01-01.2026-12-31": 1}},
            {
                "gov.irs.credits.ctc.phase_out.amount": {
                    "2026-01-01.2026-12-31": "abc"
                }
            },
        ],
    )
    def test__unreadable_policy__returns_400(self, client, policy):
        [parameter_name] = policy

        message = _refusal(_post(client, _household(), policy=policy))

        assert parameter_name in message

    @pytest.mark.parametrize(
        ("data", "content_type"),
        [
            ("{", "application/json"),
            ("[1]", "application/json"),
            ('"text"', "application/json"),
            ("{}", "text/plain"),
            ("{}", None),
        ],
    )
    def test__body_that_is_no_json_object__returns_json_400(
        self, client, data, content_type
    ):
        _refusal(
            client.post(
                "/us/calculate",
                data=data,
                content_type=content_type,
                headers=HEADERS,
            )
        )

    def test__households_the_model_refuses__return_400(self, client):
        household = _household((WAGES, {"2026": 1}))
        household["tax_units"]["unit"]["members"] = ["nobody"]

        assert "nobody" in _refusal(_post(client, household))

    def test__null_policy__is_current_law(self, client):
        assert _post(client, _household(), policy=None).status_code == 200


def _axis(**fields):
    return {
        "name": "employment_income",
        "period": "2026",
        "min": 0,
        "max": 1000,
        "count": 2,
        **fields,
    }


def _scan(client, axes, *inputs, read=(WAGES, "2026")):
    (plural, entity_id, variable), period = read
    household = _household(*inputs, (read[0], {period: None}))
    response = _post(client, {**household, "axes": axes})
    assert response.status_code == 200, response.get_data(as_text=True)
    body = response.get_json()
    return body["result"][plural][entity_id][variable][period], body


class TestScans:
    @pytest.mark.parametrize(
        "fields",
        [
            {},
            {"count": "+2"},
            {"count": 2.0},
            {"index": 0},
            {"index": 0.0},
            {"period": "year:2026"},
            {"period": 2026},
        ],
    )
    @pytest.mark.parametrize("nested", [True, False])
    def test__axis__varies_its_variable(self, client, fields, nested):
        axis = _axis(**fields)
        axes = [[axis]] if nested else [axis]

        values, body = _scan(client, axes)

        assert values == [0.0, 1000.0]
        assert body["result"]["axes"] == axes

    def test__flat_axes__are_crossed(self, client):
        values, _ = _scan(
            client, [_axis(), _axis(name="household_vehicles_owned", max=1)]
        )

        assert sorted(values) == [0.0, 0.0, 1000.0, 1000.0]

    @pytest.mark.parametrize(
        ("variable", "expected"),
        [("is_adult", [True, True]), ("state_name", ["WA", "WA"])],
    )
    def test__scan_values__keep_their_type(self, client, variable, expected):
        plural, entity_id = (
            ("people", "adult")
            if variable == "is_adult"
            else ("households", "unit")
        )
        period = "2026" if variable == "is_adult" else "year:2026"

        values, _ = _scan(
            client,
            [[_axis()]],
            read=((plural, entity_id, variable), period),
        )

        assert values == expected

    def test__yearly_axis_on_a_monthly_variable__replaces_its_input(
        self, client
    ):
        values, _ = _scan(
            client,
            [[_axis(name="snap_earned_income", max=1200)]],
            (INCOME, {"2026": 600}),
            read=(INCOME, "2026-02"),
        )

        assert values == [0.0, 100.0]

    def test__null_axes__calculate_single_values(self, client):
        values, body = _scan(client, None, read=(WAGES, "year:2026"))

        assert values == 0.0
        assert body["result"]["axes"] is None

    @pytest.mark.parametrize(
        ("axes", "location"),
        [
            ([[]], "axes[0]"),
            ([[_axis(count=None)]], "axes[0][0].count"),
            ([[_axis(count=2.5)]], "axes[0][0].count"),
            ([[_axis(), _axis(count=101)]], "axes[0][1].count"),
            ([[_axis(), _axis(count="many")]], "axes[0][1].count"),
            ([_axis(min=None)], "axes[0].min"),
            ([_axis(max="Infinity")], "axes[0].max"),
            ([_axis(index=1)], "axes[0].index"),
            ([_axis(index=-1)], "axes[0].index"),
            ([_axis(index=0.5)], "axes[0].index"),
            ([_axis(period="abc")], "axes[0].period"),
            ([_axis(period="2026-01-05")], "axes[0].period"),
            ([[_axis(), _axis(max=5)]], "axes[0][1]"),
            ([_axis(), _axis(period="year:2026")], "axes[1]"),
        ],
    )
    def test__axis_that_cannot_be_scanned__returns_400(
        self, client, axes, location
    ):
        message = _refusal(_post(client, {**_household(), "axes": axes}))

        assert f"'{location}'" in message

    def test__deprecated_axis__needs_only_a_name(self, client):
        axes = [[_axis(), {"name": "medical_out_of_pocket_expenses"}]]

        response = _post(client, {**_household(), "axes": axes})

        assert response.status_code == 200

    @pytest.mark.parametrize(
        ("axes", "location"),
        [
            ([[_axis(count=True)]], "axes[0][0].count"),
            ([[_axis(period="2026-03")]], "axes[0][0].period"),
            ([[_axis(count=1, max=None)]], "axes[0][0].max"),
            (
                [[_axis(), _axis(name="self_employment_income", count=None)]],
                "axes[0][1].count",
            ),
            (
                [[_axis(), _axis(name="self_employment_income", count=2.5)]],
                "axes[0][1].count",
            ),
            (
                [[_axis(), _axis(name="self_employment_income", count=3)]],
                "axes[0][1].count",
            ),
            (
                [[_axis(), _axis(name="household_vehicles_owned")]],
                "axes[0][1].name",
            ),
        ],
    )
    def test__axis_refused_later__still_calculates_with_a_warning(
        self, client, axes, location
    ):
        response = _post(client, {**_household(), "axes": axes})

        assert response.status_code == 200
        [warning] = response.get_json()["warnings"]
        assert f"'{location}'" in warning
        assert LATER in warning


class TestResults:
    @pytest.fixture
    def failing_snap(self, monkeypatch):
        def fail(*_args, **_kwargs):
            raise RuntimeError("private detail")

        snap = COUNTRIES["us"].tax_benefit_system.variables["snap"]
        monkeypatch.setattr(
            snap, "formulas", {"0001-01-01": fail}, raising=True
        )

    def test__output_that_fails__is_null_and_named_in_a_warning(
        self, client, failing_snap
    ):
        snap = ("spm_units", "unit", "snap")
        household = _household(
            (snap, {"2026-01": None}), (WAGES, {"2026-01": None})
        )

        body = _post(client, household).get_json()

        assert body["result"]["spm_units"]["unit"]["snap"] == {"2026-01": None}
        assert body["result"]["people"]["adult"]["employment_income"] == {
            "2026-01": 0.0
        }
        [warning] = body["warnings"]
        assert "`snap` on `spm_units/unit` for `2026-01`" in warning
        assert "private detail" not in warning

    def test__calculation_that_fails__keeps_the_error_in_the_log(
        self, client, monkeypatch, caplog
    ):
        def fail(*_args):
            raise RuntimeError("private detail")

        monkeypatch.setattr(COUNTRIES["us"], "_build_simulation", fail)

        response = _post(client, _household())

        assert response.status_code == 500
        message = response.get_json()["message"]
        assert "private detail" not in message
        reference = message.rstrip(".").split()[-1]
        assert reference in caplog.text
        assert "private detail" in caplog.text

    def test__number_that_is_not_finite__is_written_as_text(self, client):
        household = _household(
            (WAGES, {"2026": 1e40}), (WAGES, {"year:2026": None})
        )

        response = _post(client, household)

        assert response.status_code == 200
        body = json.loads(
            response.get_data(as_text=True),
            parse_constant=lambda constant: pytest.fail(
                f"{constant} is not JSON"
            ),
        )
        assert body["result"]["people"]["adult"]["employment_income"][
            "year:2026"
        ] in ("NaN", "Infinity")

    def test__output_calculated_after_another__needs_no_order(
        self, client, monkeypatch
    ):
        is_adult = COUNTRIES["us"].tax_benefit_system.variables["is_adult"]
        monkeypatch.setattr(is_adult, "requires_computation_after", "is_child")
        household = _household(
            (("people", "adult", "is_adult"), {"2026": None})
        )

        body = _post(client, household).get_json()

        assert body["result"]["people"]["adult"]["is_adult"] == {"2026": True}
        assert "warnings" not in body
