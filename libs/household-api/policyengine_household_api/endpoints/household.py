import json
import logging
from uuid import uuid4

from flask import Response, request
from policyengine_observability import record_error
from policyengine_observability import segment
from policyengine_observability import set_attribute
from pydantic import ValidationError
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge
from policyengine_household_api.country import (
    COUNTRIES,
    InvalidCalculationInputError,
    validate_policy_periods,
    write_number,
)
from policyengine_household_common.models.household import (
    HouseholdModelGeneric,
    HouseholdModelUK,
    HouseholdModelUS,
)
from policyengine_household_common.observability.segments import SegmentName
from policyengine_household_common.deprecated_inputs import (
    drop_deprecated_inputs,
)
from policyengine_household_common.household_text import (
    check_household_depth,
)
from policyengine_household_api.utils.number_inputs import read_number_inputs
from policyengine_household_api.utils.period_inputs import (
    detect_future_refusals,
    detect_period_warnings,
    validate_number_values,
    validate_period_budgets,
    validate_period_keys,
)
from policyengine_household_api.utils.scan_axes import (
    detect_axis_refusals,
    validate_axes,
    validate_scan,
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

    Raises ``ValueError`` with a user-safe message on failure.
    """
    if not isinstance(household_json, dict):
        raise ValueError("'household' must be a JSON object")

    check_household_depth(household_json)

    # Strip the axes key before running Pydantic; axes are validated
    # separately because they aren't part of the HouseholdModel schema.
    household_for_schema = {
        k: v for k, v in household_json.items() if k != "axes"
    }

    schema_cls = HOUSEHOLD_SCHEMAS.get(country_id, HouseholdModelGeneric)
    try:
        schema_cls.model_validate(household_for_schema)
    except ValidationError as e:
        # Say where each value is and what it should be, without repeating it.
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in e.errors(include_url=False, include_input=False)
        )
        raise ValueError(f"Invalid household payload: {problems}") from None


def _read_request() -> dict:
    """Return the request's JSON object, or raise ``ValueError``."""
    if not request.is_json:
        raise ValueError(
            "Send the request body as JSON, with the content type "
            "application/json."
        )
    try:
        payload = request.get_json()
    except RequestEntityTooLarge:
        raise
    except BadRequest:
        raise ValueError("The request body is not valid JSON.") from None
    if payload is not None and not isinstance(payload, dict):
        raise ValueError("The request body must be a JSON object.")
    return payload or {}


def _refuse(error: ValueError) -> Response:
    record_error(error, handled=True, status_code=400, include_stack=False)
    return _json_response(
        {"status": "error", "message": str(error)},
        status=400,
    )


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

    try:
        with segment(SegmentName.REQUEST_PARSE):
            payload = _read_request()
    except ValueError as e:
        return _refuse(e)
    household_json = payload.get("household", {})
    policy_json = payload.get("policy", {})

    country = COUNTRIES.get(country_id)
    set_attribute(
        "model_version",
        country.policyengine_bundle.get("model_version"),
    )

    # Validate inbound payload shape before reaching the compute layer.
    try:
        with segment(SegmentName.PAYLOAD_VALIDATION):
            _validate_household_payload(country_id, household_json)
            validate_axes(household_json)
    except ValueError as e:
        return _refuse(e)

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

    # Validate inbound values and period data before reaching the compute layer.
    try:
        with segment(SegmentName.PAYLOAD_VALIDATION):
            read_number_inputs(household_json, country.tax_benefit_system)
        with segment(SegmentName.PERIOD_VALIDATION):
            validate_period_keys(household_json, country.tax_benefit_system)
            validate_number_values(household_json, country.tax_benefit_system)
            validate_scan(household_json, country.tax_benefit_system)
            validate_period_budgets(
                household_json,
                country.tax_benefit_system,
            )
    except ValueError as e:
        return _refuse(e)

    # Say which parts of the request may not mean what the caller intended,
    # and which a later release will refuse.
    with segment(SegmentName.PERIOD_WARNING_DETECTION):
        request_warnings = [
            *detect_period_warnings(
                household_json, country.tax_benefit_system
            ),
            *detect_future_refusals(
                household_json, country.tax_benefit_system
            ),
            *detect_axis_refusals(household_json, country.tax_benefit_system),
        ]
    set_attribute("period_warning_count", len(request_warnings))

    # Check policy periods after household validation so clients still receive
    # the more specific household error first when both inputs are invalid.
    # calculate() itself re-validates via _cast_reform_values, so callers that
    # bypass this endpoint get the same guard.
    try:
        with segment(SegmentName.PAYLOAD_VALIDATION):
            validate_policy_periods(policy_json)
    except ValueError as e:
        return _refuse(e)

    try:
        with segment(SegmentName.CALCULATION):
            result, calculation_warnings = country.calculate_with_warnings(
                household_json, policy_json
            )
    except InvalidCalculationInputError as e:
        return _refuse(e)
    except Exception as e:
        # The error's text can describe the API's internals, so it goes in
        # the log, under a reference the caller can give.
        reference = uuid4().hex
        logging.exception("Calculation failed (reference %s)", reference)
        record_error(e, handled=True, status_code=500)
        return _json_response(
            {
                "status": "error",
                "message": (
                    "The household could not be calculated because of an "
                    "error in the API. If you report this, give the "
                    f"reference {reference}."
                ),
            },
            status=500,
        )

    response_body = dict(
        status="ok",
        message=None,
        result=result,
        policyengine_bundle=dict(country.policyengine_bundle),
    )

    warning_messages = [w.message for w in deprecation_warnings] + [
        w.message for w in request_warnings
    ]
    warning_messages.extend(calculation_warnings)
    if warning_messages:
        # Serialize to strings on the wire; the structured dataclasses
        # stay available for any future caller that wants the fields.
        response_body["warnings"] = warning_messages

    return _json_response(response_body, status=200)


def _json_response(payload: dict, *, status: int) -> Response:
    with segment(SegmentName.RESPONSE_SERIALIZATION):
        try:
            body = json.dumps(payload, allow_nan=False)
        except ValueError:
            # An input the response echoes can be a number JSON cannot hold.
            body = json.dumps(_write_numbers(payload), allow_nan=False)
    return Response(body, status, mimetype="application/json")


def _write_numbers(value):
    if isinstance(value, float):
        return write_number(value)
    if isinstance(value, dict):
        return {key: _write_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_write_numbers(item) for item in value]
    return value
