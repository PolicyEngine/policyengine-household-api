import json

import pytest
from policyengine_household_api.api import load_openapi_spec
from policyengine_household_api.constants import COUNTRY_PACKAGE_VERSIONS
from policyengine_household_api.country import validate_policy_periods
from policyengine_household_api.endpoints.household import _validate_axes
from policyengine_household_common.routing_metadata import (
    REQUESTED_VERSION_ENVIRON_KEY,
    RESOLVED_CHANNEL_ENVIRON_KEY,
)
from policyengine_household_common.config_loader import get_config_value
from tests.fixtures.country import (
    valid_household_requesting_ctc_calculation,
)


class TestCalculateEndpoint:
    auth_headers = {
        "Authorization": f"Bearer {get_config_value('auth.auth0.test_token')}",
    }

    def test_returns_policyengine_bundle(self, client):
        response = client.post(
            "/us/calculate",
            json={"household": valid_household_requesting_ctc_calculation},
            headers=self.auth_headers,
        )

        assert response.status_code == 200

        payload = json.loads(response.data)
        assert payload["policyengine_bundle"] == {
            "model_version": COUNTRY_PACKAGE_VERSIONS["us"],
            "data_version": None,
            "dataset": None,
        }

    def test__given_text_for_a_number__returns_400(self, client):
        response = client.post(
            "/us/calculate",
            json={
                "household": {
                    "people": {"you": {"age": {"2026": "12 apples"}}}
                }
            },
            headers=self.auth_headers,
        )

        assert response.status_code == 400
        assert json.loads(response.data)["message"] == (
            "Value at `people/you/age/2026` must be a number, but it is text."
        )

    @pytest.mark.parametrize(
        "household",
        [
            {"people": {"you": {"age": "12 apples"}}},
            {"person": {"age": {"2026": "12 apples"}}},
            {"age": {"2026": "12 apples"}},
            {"people": {"you": {"age": {"2026": ["12 apples"]}}}},
        ],
    )
    def test__given_text_in_any_layout__does_not_repeat_it(
        self, client, household
    ):
        response = client.post(
            "/us/calculate",
            json={"household": household},
            headers=self.auth_headers,
        )

        assert response.status_code == 400
        assert "apples" not in response.get_data(as_text=True)

    def test__given_deeply_nested_values__returns_400(self, client):
        value = "abc"
        for _ in range(300):
            value = [value]

        response = client.post(
            "/us/calculate",
            json={"household": {"people": {"you": {"age": {"2026": value}}}}},
            headers=self.auth_headers,
        )

        assert response.status_code == 400
        assert json.loads(response.data)["message"] == (
            "The household is nested too deeply."
        )

    def test__given_removed_ai_analysis_endpoint__returns_404(self, client):
        response = client.post(
            "/us/ai-analysis",
            json={},
            headers=self.auth_headers,
        )

        assert response.status_code == 404

    def test__given_legacy_ai_explainer_flag__does_not_return_tree_uuid(
        self, client
    ):
        response = client.post(
            "/us/calculate",
            json={
                "household": valid_household_requesting_ctc_calculation,
                "enable_ai_explainer": True,
            },
            headers=self.auth_headers,
        )

        assert response.status_code == 200
        payload = json.loads(response.data)
        assert "computation_tree_uuid" not in payload

    def test__given_invalid_household_shape__returns_400(self, client):
        response = client.post(
            "/us/calculate",
            json={"household": "not a dict"},
            headers=self.auth_headers,
        )
        assert response.status_code == 400
        payload = json.loads(response.data)
        assert payload["status"] == "error"

    def test__given_too_many_axes__returns_400(self, client):
        response = client.post(
            "/us/calculate",
            json={
                "household": {
                    **valid_household_requesting_ctc_calculation,
                    "axes": [[{"name": "employment_income", "count": 5}]] * 11,
                }
            },
            headers=self.auth_headers,
        )
        assert response.status_code == 400

    def test__given_axes_count_over_cap__returns_400(self, client):
        response = client.post(
            "/us/calculate",
            json={
                "household": {
                    **valid_household_requesting_ctc_calculation,
                    "axes": [[{"name": "employment_income", "count": 500}]],
                }
            },
            headers=self.auth_headers,
        )
        assert response.status_code == 400

    def test__year_keyed_input_reaches_engine(self, client):
        """Regression guard for the silent-drop bug fixed in PR #1490.

        Year-keyed numeric input on a MONTH-defined variable used to be
        silently dropped, so partner inputs read as 0 inside the engine.
        Asserts that a non-zero year-keyed input produces a different
        annual result from a zero year-keyed input — independent of which
        program rules are in force, so it survives parameter updates.
        """

        def snap_with(employment_income: int) -> float:
            household = {
                "people": {
                    "parent_1": {
                        "age": {"2026": 35},
                        "employment_income": {"2026": employment_income},
                    },
                    "parent_2": {"age": {"2026": 35}},
                    "child_1": {"age": {"2026": 7}},
                    "child_2": {"age": {"2026": 4}},
                },
                "families": {
                    "family_1": {
                        "members": [
                            "parent_1",
                            "parent_2",
                            "child_1",
                            "child_2",
                        ]
                    }
                },
                "tax_units": {
                    "tax_unit_1": {
                        "members": [
                            "parent_1",
                            "parent_2",
                            "child_1",
                            "child_2",
                        ]
                    }
                },
                "households": {
                    "household_1": {
                        "members": [
                            "parent_1",
                            "parent_2",
                            "child_1",
                            "child_2",
                        ],
                        "state_name": {"2026": "CA"},
                    }
                },
                "spm_units": {
                    "spm_unit_1": {
                        "members": [
                            "parent_1",
                            "parent_2",
                            "child_1",
                            "child_2",
                        ],
                        "snap": {"2026": None},
                    }
                },
            }
            response = client.post(
                "/us/calculate",
                json={"household": household},
                headers=self.auth_headers,
            )
            assert response.status_code == 200
            payload = json.loads(response.data)
            return payload["result"]["spm_units"]["spm_unit_1"]["snap"]["2026"]

        snap_with_earnings = snap_with(30_000)
        snap_without_earnings = snap_with(0)

        assert snap_without_earnings != snap_with_earnings, (
            "SNAP did not respond to year-keyed employment_income — "
            "the year-to-month distribution was likely dropped before "
            "reaching the engine."
        )

    def test__deprecated_input__is_dropped_with_warning(self, client):
        """A removed model variable in the payload must not crash the request.

        `medical_out_of_pocket_expenses` was removed from policyengine-us in
        1.673.0. Without warn-and-drop, partner traffic carrying it raises
        `VariableNotFoundError` → HTTP 500 and the partner sees no output
        at all. With warn-and-drop, the field is stripped before the engine
        sees it and a structured warning is appended to the response.
        """
        household = {
            **valid_household_requesting_ctc_calculation,
            "people": {
                "you": {
                    "age": {"2024": 40},
                    "medical_out_of_pocket_expenses": {"2024": 0},
                }
            },
        }

        response = client.post(
            "/us/calculate",
            json={"household": household},
            headers=self.auth_headers,
        )

        assert response.status_code == 200
        payload = json.loads(response.data)
        assert payload["status"] == "ok"
        # CTC still computes — non-medical outputs are unaffected.
        assert (
            payload["result"]["tax_units"]["tax_unit"]["ctc"]["2024"]
            is not None
        )
        # The deprecation warning is surfaced in the response.
        assert "warnings" in payload
        assert any(
            "medical_out_of_pocket_expenses" in w and "deprecated" in w.lower()
            for w in payload["warnings"]
        )

    def test__deprecated_axis_name__is_dropped_with_warning(self, client):
        household = {
            **valid_household_requesting_ctc_calculation,
            "axes": [
                [
                    {
                        "name": "medical_out_of_pocket_expenses",
                        "period": "2024",
                        "min": 0,
                        "max": 1000,
                        "count": 2,
                    }
                ]
            ],
        }

        response = client.post(
            "/us/calculate",
            json={"household": household},
            headers=self.auth_headers,
        )

        assert response.status_code == 200
        payload = json.loads(response.data)
        assert payload["status"] == "ok"
        assert (
            payload["result"]["tax_units"]["tax_unit"]["ctc"]["2024"]
            is not None
        )
        assert any(
            "medical_out_of_pocket_expenses" in w and "axes[0][0].name" in w
            for w in payload["warnings"]
        )

    def test__old_us_names__get_a_warning_not_an_error(self, client):
        on_people = [
            "or_healthier_oregon_group",
            "wa_apple_health_group",
            "msp_payment_was_allocated",
        ]
        on_spm_unit = [
            "ca_ala_general_assistance_personal_property_eligible",
            "has_co_denver_dhs_elderly_disabled",
        ]
        on_tax_unit = [
            "la_school_readiness_credit",
            "la_school_readiness_credit_refundable",
            "la_school_readiness_credit_non_refundable",
            "la_school_readiness_credit_refundable_eligible",
        ]
        household = {
            "people": {
                "you": {
                    "age": {"2026": 40},
                    **{name: {"2026": None} for name in on_people},
                }
            },
            "spm_units": {
                "spm_unit": {
                    "members": ["you"],
                    **{name: {"2026": None} for name in on_spm_unit},
                }
            },
            "tax_units": {
                "tax_unit": {
                    "members": ["you"],
                    "ctc": {"2026": None},
                    **{name: {"2026": None} for name in on_tax_unit},
                }
            },
        }

        response = client.post(
            "/us/calculate",
            json={"household": household},
            headers=self.auth_headers,
        )

        assert response.status_code == 200
        payload = json.loads(response.data)
        result = payload["result"]
        assert result["tax_units"]["tax_unit"]["ctc"]["2026"] is not None
        # A name that a later model has again is calculated, without a warning.
        for name in on_people + on_spm_unit + on_tax_unit:
            is_dropped = not any(
                name in variables
                for group in result.values()
                for variables in group.values()
            )
            is_warned = any(f"`{name}` on" in w for w in payload["warnings"])
            assert is_dropped == is_warned

    def test__old_us_name__stays_an_error_in_the_uk(self, client):
        household = {
            "people": {
                "you": {
                    "age": {"2026": 40},
                    "wa_apple_health_group": {"2026": None},
                }
            }
        }

        response = client.post(
            "/uk/calculate",
            json={"household": household},
            headers=self.auth_headers,
        )

        assert response.status_code == 400
        [error] = json.loads(response.data)["errors"]
        assert "`wa_apple_health_group`" in str(error)

    def test__plain_request__has_the_same_keys_as_ever(self, client):
        response = client.post(
            "/us/calculate",
            json={"household": valid_household_requesting_ctc_calculation},
            headers=self.auth_headers,
        )

        assert list(json.loads(response.data)) == [
            "status",
            "message",
            "result",
            "policyengine_bundle",
        ]

    def test__pregnancy_without_its_month__only_adds_a_warning(self, client):
        def post(**entries):
            household = {
                "people": {
                    "you": {
                        "age": {"2026": 28},
                        "is_pregnant": {"2026": True},
                        **entries,
                    }
                },
                "spm_units": {
                    "spm_unit": {"members": ["you"], "tanf": {"2026": None}}
                },
                "households": {
                    "household": {
                        "members": ["you"],
                        "state_name": {"2026": "HI"},
                    }
                },
            }
            response = client.post(
                "/us/calculate",
                json={"household": household},
                headers=self.auth_headers,
            )
            assert response.status_code == 200
            return json.loads(response.data)

        without = post()
        # Month 0 is what the model reads when no month is given.
        month_zero = post(current_pregnancy_month={"2026-01": 0})

        warnings = without.pop("warnings")
        assert len(warnings) == 1
        assert "`is_pregnant` on `people/you` came without" in warnings[0]
        assert (
            without["result"]["spm_units"]
            == (month_zero["result"]["spm_units"])
        )
        # The schema has an optional list of texts, and no other new key.
        schema = load_openapi_spec()["components"]["schemas"][
            "CalculateSuccessResponse"
        ]
        assert "warnings" not in schema["required"]
        assert schema["properties"]["warnings"]["items"] == {"type": "string"}
        assert type(warnings) is list and type(warnings[0]) is str
        assert set(without) == set(schema["required"])

    def test__numbers_sent_as_text__count_for_the_pregnancy_warning(
        self, client
    ):
        def warnings(**axes):
            household = {
                "people": {
                    "you": {
                        "age": {"2026": 28},
                        "is_pregnant": {"2026": True},
                    }
                },
                "households": {
                    "household": {
                        "members": ["you"],
                        "state_fips": {"2026": "+015"},
                    }
                },
                **axes,
            }
            response = client.post(
                "/us/calculate",
                json={"household": household},
                headers=self.auth_headers,
            )
            assert response.status_code == 200
            return json.loads(response.data).get("warnings", [])

        month = {
            "name": "current_pregnancy_month",
            "period": "2026-07",
            "index": " 0 ",
            "min": 7,
            "max": 8,
            "count": 2,
        }

        [warning] = warnings()
        assert "In Hawaii, cash aid" in warning
        assert warnings(axes=[[month]]) == []

    def test__unknown_input_variable__returns_400_with_errors(self, client):
        household = {
            **valid_household_requesting_ctc_calculation,
            "people": {
                "you": {
                    "age": {"2024": 40},
                    "definitely_not_a_variable": {"2024": 0},
                }
            },
        }

        response = client.post(
            "/us/calculate",
            json={"household": household},
            headers=self.auth_headers,
        )

        assert response.status_code == 400
        payload = json.loads(response.data)
        assert payload["status"] == "error"
        assert payload["message"] == "Invalid household variables."
        assert "errors" in payload
        assert any(
            "Variable `definitely_not_a_variable`" in error
            and "PolicyEngine model version" in error
            for error in payload["errors"]
        )

    def test__analytics_enabled__captures_unknown_variable_before_400(
        self, client, calculate_analytics_capture
    ):
        household = {
            **valid_household_requesting_ctc_calculation,
            "people": {
                "you": {
                    "age": {"2024": 40},
                    "definitely_not_a_variable": {"2024": 0},
                }
            },
        }

        response = client.post(
            "/us/calculate",
            json={"household": household},
            headers=self.auth_headers,
        )

        assert response.status_code == 400
        event = calculate_analytics_capture.event
        context = event.context
        unknown_variable = calculate_analytics_capture.variable_summary(
            "definitely_not_a_variable"
        )

        assert context.client_id == "test-client"
        assert context.country_id == "us"
        assert event.response_status_code == 400
        assert calculate_analytics_capture.unsupported_variable_count == 1
        assert unknown_variable.availability_status == "unsupported"
        assert unknown_variable.entity_type == "person"
        assert unknown_variable.source == "household_input"
        assert unknown_variable.period_granularity == "year"

    def test__analytics_enabled__captures_modal_routing_metadata(
        self, client, calculate_analytics_capture
    ):
        response = client.post(
            "/us/calculate",
            json={"household": valid_household_requesting_ctc_calculation},
            headers=self.auth_headers,
            environ_overrides={
                REQUESTED_VERSION_ENVIRON_KEY: "1.691.1",
                RESOLVED_CHANNEL_ENVIRON_KEY: "frontier",
            },
        )

        assert response.status_code == 200
        context = calculate_analytics_capture.context
        assert context.requested_version == "1.691.1"
        assert context.resolved_channel == "frontier"

    def test__analytics_enabled__ignores_spoofed_modal_routing_headers(
        self, client, calculate_analytics_capture
    ):
        response = client.post(
            "/us/calculate",
            json={"household": valid_household_requesting_ctc_calculation},
            headers={
                **self.auth_headers,
                "X-PolicyEngine-Requested-Version": "frontier",
                "X-PolicyEngine-Resolved-Channel": "frontier",
            },
        )

        assert response.status_code == 200
        context = calculate_analytics_capture.context
        assert context.requested_version is None
        assert context.resolved_channel is None

    def test__unknown_axis_variable__returns_400_with_errors(self, client):
        household = {
            **valid_household_requesting_ctc_calculation,
            "axes": [{"name": "definitely_not_a_variable", "count": 2}],
        }

        response = client.post(
            "/us/calculate",
            json={"household": household},
            headers=self.auth_headers,
        )

        assert response.status_code == 400
        payload = json.loads(response.data)
        assert payload["status"] == "error"
        assert any(
            "Variable `definitely_not_a_variable`" in error
            and "axes[0].name" in error
            for error in payload["errors"]
        )

    def test__given_invalid_axis_name_type__returns_400(self, client):
        household = {
            **valid_household_requesting_ctc_calculation,
            "axes": [{"name": ["not", "a", "string"], "count": 2}],
        }

        response = client.post(
            "/us/calculate",
            json={"household": household},
            headers=self.auth_headers,
        )

        assert response.status_code == 400
        payload = json.loads(response.data)
        assert payload["status"] == "error"
        assert (
            "'axes[0].name' must be a non-empty string" in payload["message"]
        )

    def test__analytics_enabled__captures_overlong_variable_names(
        self, client, calculate_analytics_capture
    ):
        long_variable_name = "very_long_" + ("x" * 251)
        household = {
            **valid_household_requesting_ctc_calculation,
            "people": {
                "you": {
                    "age": {"2024": 40},
                    long_variable_name: {"2024": 0},
                }
            },
        }

        response = client.post(
            "/us/calculate",
            json={"household": household},
            headers=self.auth_headers,
        )

        assert response.status_code == 400
        summary = calculate_analytics_capture.variable_summary(
            long_variable_name
        )
        assert summary.variable_name == long_variable_name
        assert summary.availability_status == "unsupported"

    def test__analytics_enabled__captures_distinct_overlong_variable_names(
        self, client, calculate_analytics_capture
    ):
        shared_prefix = "x" * 250
        first_variable_name = shared_prefix + "a"
        second_variable_name = shared_prefix + "b"
        household = {
            **valid_household_requesting_ctc_calculation,
            "people": {
                "you": {
                    "age": {"2024": 40},
                    first_variable_name: {"2024": 0},
                    second_variable_name: {"2024": 1},
                }
            },
        }

        response = client.post(
            "/us/calculate",
            json={"household": household},
            headers=self.auth_headers,
        )

        assert response.status_code == 400
        overlong_summaries = [
            summary
            for summary in calculate_analytics_capture.variable_summaries
            if summary.variable_name
            in {first_variable_name, second_variable_name}
        ]
        assert len(overlong_summaries) == 2
        assert {summary.variable_name for summary in overlong_summaries} == {
            first_variable_name,
            second_variable_name,
        }
        assert all(
            summary.availability_status == "unsupported"
            for summary in overlong_summaries
        )
        assert calculate_analytics_capture.unsupported_variable_count == 2


class TestAxesValidation:
    @pytest.mark.parametrize(
        "household,message",
        [
            ({"axes": "not a list"}, "'axes' must be a list"),
            ({"axes": ["not an object"]}, "'axes[0]' must be an object"),
            (
                {"axes": [{"name": "employment_income", "count": "many"}]},
                "'axes[0].count' must be an integer",
            ),
            (
                {"axes": [{"name": ["employment_income"], "count": 2}]},
                "'axes[0].name' must be a non-empty string",
            ),
            (
                {"axes": [{"name": "employment_income", "count": 0}]},
                "'axes[0].count' must be between 1 and 100",
            ),
            (
                {"axes": [{"name": "employment_income", "count": -1}]},
                "'axes[0].count' must be between 1 and 100",
            ),
        ],
    )
    def test__given_invalid_axes__raises_value_error(self, household, message):
        with pytest.raises(ValueError) as error:
            _validate_axes(household)

        assert message in str(error.value)

    @pytest.mark.parametrize(
        "household",
        [
            {},
            {"axes": []},
            {"axes": [{"name": "employment_income"}]},
            {"axes": [{"name": "employment_income", "count": "2"}]},
            {
                "axes": [
                    [
                        {"name": "employment_income", "count": 2},
                        {"name": "age"},
                    ]
                ]
            },
        ],
    )
    def test__given_valid_axes__does_not_raise(self, household):
        _validate_axes(household)


class TestPolicyPeriodValidation:
    @pytest.mark.parametrize(
        "policy,message",
        [
            ("not a dict", "'policy' must be a JSON object"),
            (
                {"gov.some.parameter": "not a dict"},
                "'policy.gov.some.parameter' must be a JSON object",
            ),
            (
                {"gov.some.parameter": {"2026-01-01": 1}},
                "Invalid policy period key `2026-01-01`",
            ),
            (
                {"gov.some.parameter": {"2026": 1}},
                "Invalid policy period key `2026`",
            ),
            (
                {"gov.some.parameter": {"a.b.c": 1}},
                "Invalid policy period key `a.b.c`",
            ),
            (
                {"gov.some.parameter": {"garbage.2026-12-31": 1}},
                "Invalid policy period key `garbage.2026-12-31`",
            ),
        ],
    )
    def test__given_invalid_policy_periods__raises_value_error(
        self, policy, message
    ):
        with pytest.raises(ValueError) as error:
            validate_policy_periods(policy)

        assert message in str(error.value)

    @pytest.mark.parametrize(
        "policy",
        [
            None,
            {},
            {"gov.some.parameter": {"2026-01-01.2026-12-31": 1}},
            # Bare years are valid instants, so year.year pairs pass.
            {"gov.some.parameter": {"2026.2027": 1}},
        ],
    )
    def test__given_valid_policy_periods__does_not_raise(self, policy):
        validate_policy_periods(policy)

    def test__given_malformed_policy_period__endpoint_returns_400(
        self, client
    ):
        response = client.post(
            "/us/calculate",
            json={
                "household": valid_household_requesting_ctc_calculation,
                "policy": {
                    "gov.irs.deductions.standard.amount.SINGLE": {
                        "2026-01-01": 30_000,
                    }
                },
            },
            headers=TestCalculateEndpoint.auth_headers,
        )

        assert response.status_code == 400
        payload = json.loads(response.data)
        assert payload["status"] == "error"
        # startswith pins the endpoint's own validation call: if a
        # refactor drops it, the same error still arrives via
        # calculate() but wrapped in an "Error calculating household
        # under policy:" prefix, and this assertion catches the
        # message-contract change.
        assert payload["message"].startswith("Invalid policy period key")

    def test__given_invalid_variable_and_malformed_policy__variable_error_wins(
        self, client
    ):
        # Household variable validation still runs before policy validation,
        # so clients receive the more specific household error first.
        household = {
            **valid_household_requesting_ctc_calculation,
            "people": {
                "you": {
                    "age": {"2024": 40},
                    "not_a_real_variable": {"2024": 1},
                }
            },
        }
        response = client.post(
            "/us/calculate",
            json={
                "household": household,
                "policy": {"gov.some.parameter": {"2026": 1}},
            },
            headers=TestCalculateEndpoint.auth_headers,
        )

        assert response.status_code == 400
        payload = json.loads(response.data)
        assert payload["message"] == "Invalid household variables."

    def test__given_geography_conflict_error__endpoint_returns_400(
        self, client, monkeypatch
    ):
        class GeographyConflictError(ValueError):
            pass

        from policyengine_household_api.country import COUNTRIES

        def _raise_conflict(*_args, **_kwargs):
            raise GeographyConflictError(
                "Incompatible geographic inputs: state_code='CA', zip_code='10001'."
            )

        monkeypatch.setattr(COUNTRIES["us"], "calculate", _raise_conflict)
        response = client.post(
            "/us/calculate",
            json={"household": valid_household_requesting_ctc_calculation},
            headers=TestCalculateEndpoint.auth_headers,
        )

        assert response.status_code == 400
        assert json.loads(response.data) == {
            "status": "error",
            "code": "geography_conflict",
            "message": (
                "Incompatible geographic inputs: state_code='CA', zip_code='10001'."
            ),
        }

    def test__given_calculation_time_geography_conflict__endpoint_returns_400(
        self, client, monkeypatch
    ):
        class GeographyConflictError(ValueError):
            pass

        from policyengine_household_api.country import COUNTRIES

        us_country = COUNTRIES["us"]
        orig_build = us_country._build_simulation

        def _build_with_conflict(normalized_household, reform):
            system, sim = orig_build(normalized_household, reform)

            def _raise_on_calc(*_args, **_kwargs):
                raise GeographyConflictError(
                    "Calculation-time geography conflict: state_code='CA', zip_code='10001'."
                )

            monkeypatch.setattr(sim, "calculate", _raise_on_calc)
            return system, sim

        monkeypatch.setattr(
            us_country, "_build_simulation", _build_with_conflict
        )
        response = client.post(
            "/us/calculate",
            json={"household": valid_household_requesting_ctc_calculation},
            headers=TestCalculateEndpoint.auth_headers,
        )

        assert response.status_code == 400
        assert json.loads(response.data) == {
            "status": "error",
            "code": "geography_conflict",
            "message": (
                "Calculation-time geography conflict: state_code='CA', zip_code='10001'."
            ),
        }

    def test__given_wrapped_calculation_time_geography_conflict__endpoint_returns_400(
        self, client, monkeypatch
    ):
        class GeographyConflictError(ValueError):
            pass

        from policyengine_household_api.country import COUNTRIES

        us_country = COUNTRIES["us"]
        orig_build = us_country._build_simulation

        def _build_with_wrapped_conflict(normalized_household, reform):
            system, sim = orig_build(normalized_household, reform)

            def _raise_on_calc(*_args, **_kwargs):
                conflict = GeographyConflictError(
                    "Wrapped geography conflict: state_code='CA', zip_code='10001'."
                )
                raise RuntimeError("model formula failed") from conflict

            monkeypatch.setattr(sim, "calculate", _raise_on_calc)
            return system, sim

        monkeypatch.setattr(
            us_country, "_build_simulation", _build_with_wrapped_conflict
        )
        response = client.post(
            "/us/calculate",
            json={"household": valid_household_requesting_ctc_calculation},
            headers=TestCalculateEndpoint.auth_headers,
        )

        # The body carries the resolver's message, not the wrapper's.
        assert response.status_code == 400
        assert json.loads(response.data) == {
            "status": "error",
            "code": "geography_conflict",
            "message": (
                "Wrapped geography conflict: state_code='CA', zip_code='10001'."
            ),
        }

    def test__given_construction_conflict_only_in_context__endpoint_returns_400(
        self, client, monkeypatch
    ):
        class GeographyConflictError(ValueError):
            pass

        from policyengine_household_api.country import COUNTRIES

        def _build_with_divergent_chain(*_args, **_kwargs):
            # The wrapper's explicit cause is unrelated, so the conflict
            # is reachable only through the wrapper's __context__.
            try:
                raise GeographyConflictError(
                    "Context-only construction conflict: state_code='CA', zip_code='10001'."
                )
            except GeographyConflictError:
                raise RuntimeError("wrapper") from ValueError("secondary")

        monkeypatch.setattr(
            COUNTRIES["us"], "_build_simulation", _build_with_divergent_chain
        )
        response = client.post(
            "/us/calculate",
            json={"household": valid_household_requesting_ctc_calculation},
            headers=TestCalculateEndpoint.auth_headers,
        )

        assert response.status_code == 400
        assert json.loads(response.data) == {
            "status": "error",
            "code": "geography_conflict",
            "message": (
                "Context-only construction conflict: state_code='CA', zip_code='10001'."
            ),
        }

    def test__given_calculation_conflict_only_in_context__endpoint_returns_400(
        self, client, monkeypatch
    ):
        class GeographyConflictError(ValueError):
            pass

        from policyengine_household_api.country import COUNTRIES

        us_country = COUNTRIES["us"]
        orig_build = us_country._build_simulation

        def _build_with_divergent_chain(normalized_household, reform):
            system, sim = orig_build(normalized_household, reform)

            def _raise_on_calc(*_args, **_kwargs):
                # The wrapper's explicit cause is unrelated, so the
                # conflict is reachable only through its __context__.
                try:
                    raise GeographyConflictError(
                        "Context-only calculation conflict: state_code='CA', zip_code='10001'."
                    )
                except GeographyConflictError:
                    raise RuntimeError("wrapper") from ValueError("secondary")

            monkeypatch.setattr(sim, "calculate", _raise_on_calc)
            return system, sim

        monkeypatch.setattr(
            us_country, "_build_simulation", _build_with_divergent_chain
        )
        response = client.post(
            "/us/calculate",
            json={"household": valid_household_requesting_ctc_calculation},
            headers=TestCalculateEndpoint.auth_headers,
        )

        assert response.status_code == 400
        assert json.loads(response.data) == {
            "status": "error",
            "code": "geography_conflict",
            "message": (
                "Context-only calculation conflict: state_code='CA', zip_code='10001'."
            ),
        }

    def test__given_cyclic_error_chain_at_construction__endpoint_returns_500(
        self, client, monkeypatch
    ):
        from policyengine_household_api.country import COUNTRIES

        raised = []

        def _build_with_cyclic_chain(*_args, **_kwargs):
            first = RuntimeError("cyclic chain")
            second = ValueError("cyclic partner")
            # first -> second -> first through __context__, and second
            # -> first through __cause__ too, so a walk over both links
            # ends only by skipping exceptions it has already seen.
            first.__context__ = second
            second.__context__ = first
            second.__cause__ = first
            raised.append((first, second))
            raise first

        monkeypatch.setattr(
            COUNTRIES["us"], "_build_simulation", _build_with_cyclic_chain
        )
        response = client.post(
            "/us/calculate",
            json={"household": valid_household_requesting_ctc_calculation},
            headers=TestCalculateEndpoint.auth_headers,
        )

        assert response.status_code == 500
        assert json.loads(response.data) == {
            "status": "error",
            "message": "Error calculating household under policy: cyclic chain",
        }
        # The raise left the loop intact, so the walk did meet a cycle.
        [(first, second)] = raised
        assert first.__context__ is second
        assert second.__context__ is first

    def test__given_cyclic_error_chain_at_calculation__variable_stays_null(
        self, client, monkeypatch
    ):
        from policyengine_household_api.country import COUNTRIES

        us_country = COUNTRIES["us"]
        orig_build = us_country._build_simulation
        raised = []

        def _build_with_cyclic_chain(normalized_household, reform):
            system, sim = orig_build(normalized_household, reform)

            def _raise_on_calc(*_args, **_kwargs):
                first = RuntimeError("cyclic chain")
                second = ValueError("cyclic partner")
                first.__context__ = second
                second.__context__ = first
                second.__cause__ = first
                raised.append((first, second))
                raise first

            monkeypatch.setattr(sim, "calculate", _raise_on_calc)
            return system, sim

        monkeypatch.setattr(
            us_country, "_build_simulation", _build_with_cyclic_chain
        )
        response = client.post(
            "/us/calculate",
            json={"household": valid_household_requesting_ctc_calculation},
            headers=TestCalculateEndpoint.auth_headers,
        )

        # No conflict on the loop, so the per-variable error stays
        # null with HTTP 200, as for any other calculation error.
        assert response.status_code == 200
        payload = json.loads(response.data)
        assert payload["status"] == "ok"
        assert payload["result"]["tax_units"]["tax_unit"]["ctc"] == {
            "2024": None
        }
        [(first, second)] = raised
        assert first.__context__ is second
        assert second.__context__ is first

    def test__given_axes_requesting_string_geography_id__keeps_string_type(
        self,
    ):
        import numpy as np
        from policyengine_household_api.country import COUNTRIES

        us_country = COUNTRIES["us"]

        class _StrVar:
            value_type = str

        res = us_country._axes_result_values_standard(
            np.array(["06001", "06001"]), 1, 0, _StrVar()
        )
        assert res == ["06001", "06001"]
