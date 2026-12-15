import json
import logging
from flask import Response, request
from policyengine_observability import record_error
from policyengine_observability import segment
from policyengine_observability import set_attribute
from pydantic import ValidationError
from werkzeug.exceptions import HTTPException
from policyengine_household_api.country import (
    COUNTRIES,
    CalculationInputError,
    PolicyEngineCountry,
    axis_dimensions,
    detect_period_warnings,
    is_finite_number,
    normalize_axes,
    validate_numeric_input_strings,
    validate_period_budgets,
    validate_period_keys,
    validate_policy_periods,
)
from policyengine_household_common.models.household import (
    HouseholdModelGeneric,
    HouseholdModelUK,
    HouseholdModelUS,
)
from policyengine_household_common.observability.segments import SegmentName
from policyengine_household_common.deprecated_inputs import (
    DEPRECATED_VARIABLES,
    drop_deprecated_inputs,
)
from policyengine_household_api.utils.variable_validation import (
    validate_household_variables,
)
from policyengine_household_api.utils.validate_country import validate_country


# Per-country household schemas used to validate inbound /calculate
# payloads. The `us` and `uk` models extend the generic base with the
# extra entity groups they allow.
HOUSEHOLD_SCHEMAS = {
    "us": HouseholdModelUS,
    "uk": HouseholdModelUK,
}


def _validate_household_payload(country_id: str, household_json: dict) -> None:
    """Validate a household payload against the country-specific schema.

    Raises ``CalculationInputError`` with a user-safe message on failure.
    """
    if not isinstance(household_json, dict):
        raise CalculationInputError("'household' must be a JSON object")

    # Strip the axes key before running Pydantic; axes are validated
    # separately because they aren't part of the HouseholdModel schema.
    household_for_schema = {
        k: v for k, v in household_json.items() if k != "axes"
    }

    schema_cls = HOUSEHOLD_SCHEMAS.get(country_id, HouseholdModelGeneric)
    try:
        schema_cls.model_validate(household_for_schema)
    except ValidationError as e:
        raise CalculationInputError(f"Invalid household payload: {e}") from e


def _validate_finite_numbers(value, path: list[str | int]) -> None:
    if isinstance(value, dict):
        children = value.items()
    elif isinstance(value, list):
        children = enumerate(value)
    else:
        if isinstance(value, (int, float)) and not is_finite_number(value):
            location = ".".join(str(key) for key in path)
            raise CalculationInputError(
                f"`{location}` must be a finite number."
            )
        return

    for key, child in children:
        path.append(key)
        _validate_finite_numbers(child, path)
        path.pop()


@validate_country
def get_calculate(country_id: str, add_missing: bool = False) -> Response:
    """Lightweight endpoint for passing in household JSON objects and calculating without storing data.

    Args:
        country_id (str): The country ID.
        add_missing (bool = False): Whether or not to populate all
            possible variables into the household object; this is a special
            use case and should usually be kept at its default setting.
    """

    set_attribute("country_id", country_id)

    country = COUNTRIES.get(country_id)
    set_attribute(
        "model_version",
        country.policyengine_bundle.get("model_version"),
    )

    try:
        with segment(SegmentName.REQUEST_PARSE):
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                raise CalculationInputError(
                    "Request body must be a JSON object"
                )
            household_json = payload.get("household", {})
            policy_json = payload.get("policy", {})
        return _calculate(country, household_json, policy_json)
    except HTTPException:
        # Let Flask handle HTTP errors encountered while reading the body.
        raise
    except CalculationInputError as e:
        record_error(e, handled=True, status_code=400, include_stack=False)
        return _json_response(
            {"status": "error", "message": str(e)}, status=400
        )
    except Exception as e:
        logging.exception(e)
        record_error(e, handled=True, status_code=500)
        return _json_response(
            {
                "status": "error",
                "message": f"Error calculating household under policy: {e}",
            },
            status=500,
        )


def _calculate(
    country: PolicyEngineCountry, household_json: dict, policy_json: dict
) -> Response:
    with segment(SegmentName.PAYLOAD_VALIDATION):
        _validate_household_payload(country.country_id, household_json)
        _validate_finite_numbers(household_json, ["household"])
        # Save the submitted paths before the deprecation filter compacts axes.
        dimensions = axis_dimensions(
            household_json, exclude=DEPRECATED_VARIABLES
        )
        validate_numeric_input_strings(
            household_json, country.tax_benefit_system
        )

    with segment(SegmentName.VARIABLE_VALIDATION):
        variable_errors = validate_household_variables(
            household=household_json,
            system=country.tax_benefit_system,
            model_version=country.policyengine_bundle["model_version"],
        )
    if variable_errors:
        set_attribute("variable_error_count", len(variable_errors))
        record_error(
            ValueError("Invalid household variables."),
            handled=True,
            status_code=400,
            include_stack=False,
        )
        return _json_response(
            {
                "status": "error",
                "message": "Invalid household variables.",
                "errors": [error.message for error in variable_errors],
            },
            status=400,
        )

    # Strip deprecated inputs from a copy before period validation so
    # partners who still pass removed/renamed variables get a warning +
    # working response instead of a `VariableNotFoundError` HTTP 500.
    with segment(SegmentName.DEPRECATED_INPUT_FILTER):
        deprecated_inputs = drop_deprecated_inputs(household_json)
    household_json = deprecated_inputs.household
    deprecation_warnings = deprecated_inputs.warnings
    set_attribute(
        "deprecated_warning_count",
        len(deprecation_warnings),
    )

    # Validate inbound period data before reaching the compute layer.
    try:
        with segment(SegmentName.PERIOD_VALIDATION):
            validate_period_keys(household_json, country.tax_benefit_system)
            validate_period_budgets(
                household_json,
                country.tax_benefit_system,
            )
    except ValueError as e:
        raise CalculationInputError(str(e)) from e

    # Detect partial monthly input + annual output combinations so partners
    # see a heads-up that some months will read the engine's fallback. v1
    # has no such warning; this is purely additive diagnostic.
    with segment(SegmentName.PERIOD_WARNING_DETECTION):
        period_warnings = detect_period_warnings(
            household_json,
            country.tax_benefit_system,
        )
    set_attribute("period_warning_count", len(period_warnings))

    # Check policy periods after household validation so clients still receive
    # the more specific household error first when both inputs are invalid.
    # calculate() itself re-validates via _cast_reform_values, so callers that
    # bypass this endpoint get the same guard.
    with segment(SegmentName.PAYLOAD_VALIDATION):
        axes = normalize_axes(
            household_json,
            country.tax_benefit_system,
            country.default_input_period,
            dimensions=dimensions,
        )
        if policy_json is None:
            raise CalculationInputError("'policy' must be a JSON object")
        try:
            validate_policy_periods(policy_json)
        except ValueError as e:
            raise CalculationInputError(str(e)) from e
        _validate_finite_numbers(policy_json, ["policy"])

    with segment(SegmentName.CALCULATION):
        result = country.calculate(
            household_json, policy_json, _normalized_axes=axes
        )
    response_body = {
        "status": "ok",
        "message": None,
        "result": result,
        "policyengine_bundle": dict(country.policyengine_bundle),
    }

    warning_messages = [w.message for w in deprecation_warnings] + [
        w.message for w in period_warnings
    ]
    if warning_messages:
        # Serialize to strings on the wire; the structured dataclasses
        # stay available for any future caller that wants the fields.
        response_body["warnings"] = warning_messages

    return _json_response(response_body, status=200)


def _json_response(payload: dict, *, status: int) -> Response:
    with segment(SegmentName.RESPONSE_SERIALIZATION):
        body = json.dumps(payload, allow_nan=False)
    return Response(body, status, mimetype="application/json")
