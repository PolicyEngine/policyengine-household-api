import importlib
from flask import Response
import json
from policyengine_core.taxbenefitsystems import TaxBenefitSystem
from policyengine_household_api.constants import COUNTRY_PACKAGE_VERSIONS
from typing import Union
from policyengine_household_api.utils.json import get_safe_json
from policyengine_household_api.utils.number_inputs import read_number_inputs
from policyengine_core.parameters import (
    ParameterNode,
    Parameter,
    ParameterScale,
    ParameterScaleBracket,
)
from policyengine_core.parameters import get_parameter
from policyengine_core.model_api import Enum
from policyengine_core.periods import instant, period as parse_period
from policyengine_core.tools import eval_expression
import copy
import math
import numpy as np
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from sys import int_info


# ---------------------------------------------------------------------------
# Period key parsing
# ---------------------------------------------------------------------------
#
# Accept core aliases for single calendar periods without accepting spans.


def _parsed_period(period_key: str):
    """Parse a single calendar key or the special ETERNITY key."""
    if not isinstance(period_key, str):
        return None
    try:
        parsed = parse_period(period_key)
    except (TypeError, ValueError):
        return None
    if parsed.unit == "eternity":
        return parsed
    if parsed.size != 1:
        return None
    if parsed.unit == "year" and parsed.start.month != 1:
        return None
    if parsed.unit in ("year", "month") and parsed.start.day != 1:
        return None
    return parsed


def _calendar_key(parsed) -> str | None:
    if parsed is None:
        return None
    year = f"{parsed.start.year:04d}"
    if parsed.unit == "year":
        return year
    if parsed.unit == "month":
        return f"{year}-{parsed.start.month:02d}"
    return None


def _canonicalize_calendar_inputs(period_map: dict) -> None:
    """Use one engine key per calendar period, retaining output requests."""
    inputs = {}
    for key, value in list(period_map.items()):
        if value is None:
            continue
        canonical = _calendar_key(_parsed_period(key))
        if canonical is not None:
            inputs[canonical] = value
            if canonical != key:
                del period_map[key]
    period_map.update(inputs)


def _is_year_key(period_key: str) -> bool:
    parsed = _parsed_period(period_key)
    return parsed is not None and parsed.unit == "year"


def _is_numeric(value) -> bool:
    """True for int/float numerics; rejects bool because ``bool`` ⊂ ``int`` in Python."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# ---------------------------------------------------------------------------
# Household walk
# ---------------------------------------------------------------------------
#
# Validation, warning detection, and YEAR-key expansion all need the same
# household traversal: skip the top-level ``axes`` list, descend into each
# entity instance, and yield each ``(variable, period_map)`` pair. A single
# slot walker lets each pass focus on its rule instead of repeating the
# nested-loop boilerplate.


@dataclass(frozen=True)
class _VariableSlot:
    """A located period-map for one variable on one entity instance.

    ``period_map`` is the live dict, so callers that want to mutate it
    (the normalizer) and callers that only read (the validators and the
    warning detector) can share the same iterator.
    """

    entity_plural: str
    entity_id: str
    variable_name: str
    variable: object
    period_map: dict


def _walk_variable_slots(household: dict, system):
    """Yield a ``_VariableSlot`` for every (entity, variable) period map.

    Skips the top-level ``axes`` list, any non-dict value, and any
    variable name the system doesn't recognize (Pydantic rejects unknown
    names upstream; this is defense-in-depth so a stray key can't crash
    the walk).
    """
    for entity_plural, entities in (household or {}).items():
        if entity_plural == "axes" or not isinstance(entities, dict):
            continue
        for entity_id, entity_data in entities.items():
            if not isinstance(entity_data, dict):
                continue
            for variable_name, period_map in entity_data.items():
                if not isinstance(period_map, dict):
                    continue
                variable = system.variables.get(variable_name)
                if variable is None:
                    continue
                yield _VariableSlot(
                    entity_plural=entity_plural,
                    entity_id=entity_id,
                    variable_name=variable_name,
                    variable=variable,
                    period_map=period_map,
                )


# ---------------------------------------------------------------------------
# Period-key validation
# ---------------------------------------------------------------------------


def validate_period_keys(household: dict, system) -> None:
    """Validate calendar years and months, and native day or eternity keys.

    policyengine-core's ``period()`` raises on malformed strings; without
    this check the engine would silently ignore the slot and the partner
    would see a confusing zero. Surfacing it as a 400 with the offending
    key gives them an explicit signal. Pydantic doesn't validate
    period-key strings today, so this is the single defensive checkpoint.
    """
    for slot in _walk_variable_slots(household, system):
        for period_key in slot.period_map:
            parsed = _parsed_period(period_key)
            if parsed is None or parsed.unit not in (
                "year",
                "month",
                slot.variable.definition_period,
            ):
                raise ValueError(
                    f"Invalid period key `{period_key}` for "
                    f"`{slot.variable_name}` on "
                    f"`{slot.entity_plural}/{slot.entity_id}`. "
                    f'Expected a year (e.g. "2026") or a month '
                    f'(e.g. "2026-01"), or a day or ETERNITY key '
                    f"for a variable defined at that period."
                )


# ---------------------------------------------------------------------------
# Period-shape warnings
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PartialMonthlyInputWarning:
    """Partial-month input on a MONTH-defined variable, paired with an
    annual output request on another MONTH-defined variable for the same
    year. The unset months read the engine's fallback (often 0, sometimes
    a formula-derived value), which can change the annual sum.
    """

    variable: str
    entity_plural: str
    entity_id: str
    year: str
    months_set: tuple[int, ...]

    @property
    def message(self) -> str:
        sample = ", ".join(f"{self.year}-{m:02d}" for m in self.months_set[:3])
        if len(self.months_set) > 3:
            sample += ", ..."
        missing = 12 - len(self.months_set)
        return (
            f"`{self.variable}` on `{self.entity_plural}/{self.entity_id}` was keyed "
            f"for {len(self.months_set)} of 12 months in {self.year} ({sample}); "
            f"the remaining {missing} months will read the engine's "
            f"fallback value (often 0, sometimes a formula-derived value), "
            f"not the value you set. Because an annual output is requested "
            f"for {self.year}, those fallback values can affect the annual "
            f"result. To get an accurate "
            f'annual figure, either send a yearly key (`{{"{self.year}": V}}`) '
            f"or set all 12 monthly keys."
        )


# Type alias for any warning the detector can emit.
PeriodWarning = PartialMonthlyInputWarning


def detect_period_warnings(household: dict, system) -> list[PeriodWarning]:
    """Return structured warnings for surprising request shapes.

    Currently surfaces one kind of warning:

    - ``PartialMonthlyInputWarning`` — partial monthly input on a
      MONTH-defined variable paired with an annual output request for
      the same year on any MONTH-defined variable. The unset months read
      the engine's fallback (often 0, sometimes a formula-derived value),
      which can change the annual sum.

    The hosted v1 API doesn't emit any warnings; this is purely additive
    partner-facing diagnostic — the numeric output is unchanged.
    """
    warnings: list[PeriodWarning] = []
    annual_month_output_years: set[str] = set()
    monthly_inputs: dict[tuple[str, str, str, str], set[int]] = {}
    # `(variable, entity, year)` tuples whose period map already carries a
    # non-null year-key input. The normalizer fills the unset months from
    # the year-input remainder, so the partial-monthly hazard does not
    # apply — the unset months don't read the engine's fallback.
    years_with_year_input: set[tuple[str, str, str, str]] = set()

    for slot in _walk_variable_slots(household, system):
        is_month_var = slot.variable.definition_period == "month"
        for period_key, value in slot.period_map.items():
            if not is_month_var:
                continue
            parsed = _parsed_period(period_key)
            if parsed is None:
                continue
            year = f"{parsed.start.year:04d}"
            if value is None:
                # Annual nulls on MONTH vars arm the missing-month
                # hazard. YEAR-defined vars don't have months.
                if parsed.unit == "year":
                    annual_month_output_years.add(year)
                continue
            if parsed.unit == "year":
                years_with_year_input.add(
                    (
                        slot.variable_name,
                        slot.entity_plural,
                        slot.entity_id,
                        year,
                    )
                )
                continue
            if parsed.unit != "month":
                continue
            key = (
                slot.variable_name,
                slot.entity_plural,
                slot.entity_id,
                year,
            )
            monthly_inputs.setdefault(key, set()).add(parsed.start.month)

    for (
        variable_name,
        entity_plural,
        entity_id,
        year,
    ), months in monthly_inputs.items():
        if year not in annual_month_output_years:
            continue
        if len(months) >= 12:
            continue
        # If the same period map also has a non-null year input for this
        # year, the normalizer fills the unset months from the remainder
        # — there's no missing-month hazard to warn about.
        if (
            variable_name,
            entity_plural,
            entity_id,
            year,
        ) in years_with_year_input:
            continue
        warnings.append(
            PartialMonthlyInputWarning(
                variable=variable_name,
                entity_plural=entity_plural,
                entity_id=entity_id,
                year=year,
                months_set=tuple(sorted(months)),
            )
        )
    return warnings


# ---------------------------------------------------------------------------
# Period-key normalization
# ---------------------------------------------------------------------------
#
# When a numeric MONTH-defined variable receives both a year-key and same-
# year monthly-key inputs, the API mirrors the hosted v1 API and OpenFisca's
# ``set_input_divide_by_period``: treat the year value as the annual total,
# subtract any explicit monthly inputs, and split the remainder evenly
# across the unset months (raw float, no rounding). Boolean / string / enum
# year values broadcast to the unset months unchanged.


def _is_numeric_value_type(variable) -> bool:
    """True iff the variable's value_type is int or float (excluding bool)."""
    vt = variable.value_type
    return vt in (int, float)


def validate_period_budgets(household: dict, system) -> None:
    """Validate annual totals and the amount to assign to each unset month.

    Quoted amounts are resolved before conversion to the variable's storage
    type. With 12 explicit months, compare decimal amounts. Otherwise,
    check that the variable can store each unset month's share.
    """
    for slot in _walk_variable_slots(household, system):
        if slot.variable.definition_period != "month":
            continue
        if not _is_numeric_value_type(slot.variable):
            continue
        _check_year_budget(slot)


def _check_year_budget(slot: _VariableSlot) -> None:
    period_map = slot.period_map.copy()
    _canonicalize_calendar_inputs(period_map)
    for period_key, value in period_map.items():
        if not _is_year_key(period_key):
            continue
        annual_value = _annual_budget_value(value, slot.variable, period_key)
        if annual_value is None:
            continue
        explicit_months = _explicit_month_values(
            period_map, period_key, slot.variable
        )
        if len(explicit_months) < 12:
            _monthly_budget_share(
                annual_value, explicit_months, slot.variable, period_key
            )
        else:
            explicit_sum = sum(explicit_months)
            if explicit_sum != annual_value:
                raise ValueError(
                    f"Inconsistent input: monthly values for `{slot.variable_name}` on "
                    f"`{slot.entity_plural}/{slot.entity_id}` in {period_key} sum to "
                    f"{explicit_sum}, which doesn't match the annual total {value}."
                )
        for month_key, month_value in _explicit_month_inputs(
            period_map, period_key
        ):
            try:
                _check_budget_storage(month_value, slot.variable)
            except (ArithmeticError, TypeError, ValueError) as error:
                raise ValueError(
                    f"Monthly amount for `{slot.variable_name}` in {month_key} "
                    "is outside the supported numeric range."
                ) from error


def _normalize_period_keys(household: dict, system) -> dict:
    """Return a deep-copied household with YEAR-keyed inputs expanded to months.

    policyengine-core's ``Simulation(situation=...)`` silently drops a year-
    period assignment on a MONTH-defined variable (see issue #1489). The
    hosted v1 API distributes the annual value across the year so partners
    get a sensible answer. To match that behavior, this normalizer walks the
    situation, looks up each variable's ``definition_period``, and rewrites
    YEAR-keyed values for MONTH-defined variables before the engine sees them.

    Behavior per value type:

    - **numeric totals**: numbers and quoted numeric inputs on numeric
      variables supply the annual total. Explicit monthly inputs override
      those months and the remainder is split evenly as a float.
    - **broadcast inputs**: other year values are copied to unset months.
      Explicit monthly values still override.
    - **null (output request)**: the YEAR key is left alone for the engine
      to calculate the annual result.

    The original household is never mutated, so the response can echo the
    partner's keys verbatim.
    """
    normalized = copy.deepcopy(household)
    for slot in _walk_variable_slots(normalized, system):
        output_keys = [
            key for key, value in slot.period_map.items() if value is None
        ]
        _canonicalize_calendar_inputs(slot.period_map)
        if slot.variable.definition_period != "month":
            continue
        _expand_year_keys_in_place(slot.period_map, slot.variable)
        # An annual input alias may have shared a calendar year with an output.
        for key in output_keys:
            slot.period_map.setdefault(key, None)
    return normalized


def _expand_year_keys_in_place(period_map: dict, variable) -> None:
    is_numeric = _is_numeric_value_type(variable)
    for period_key in list(period_map.keys()):
        if not _is_year_key(period_key):
            continue
        value = period_map[period_key]
        if value is None:
            continue
        annual_value = (
            _annual_budget_value(value, variable, period_key)
            if is_numeric
            else None
        )
        if annual_value is not None:
            _distribute_numeric_year_value(
                period_map, period_key, annual_value, variable
            )
        else:
            _broadcast_year_value(period_map, period_key, value)


_JSON_NUMBER = re.compile(
    r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?"
)


def _numeric_budget_value(value, variable) -> Fraction:
    if isinstance(value, str):
        return _quoted_budget_value(value, variable)
    if isinstance(value, bool):
        value = variable.check_set_value(value)
    return Fraction(str(value))


def _quoted_budget_value(value: str, variable) -> Fraction:
    literal = value.strip()
    if _JSON_NUMBER.fullmatch(literal):
        return _decimal_budget_value(Decimal(literal))

    try:
        evaluated = eval_expression(value)
    except SyntaxError as error:
        raise ValueError("Invalid quoted numeric value.") from error
    if isinstance(evaluated, np.ndarray) and evaluated.ndim == 0:
        evaluated = evaluated.item()
    if _is_numeric(evaluated):
        try:
            decimal = Decimal(literal)
        except InvalidOperation:
            return Fraction(str(evaluated))
        return _decimal_budget_value(decimal)
    return Fraction(str(variable.check_set_value(value)))


def _decimal_budget_value(value: Decimal) -> Fraction:
    if not value.is_finite():
        raise ValueError("Expected a finite numeric amount.")
    if value.is_zero():
        return Fraction(0)

    # Bound integer expansion for values with a large exponent or coefficient.
    _, digits, exponent = value.as_tuple()
    digit_limit = int_info.default_max_str_digits
    if len(digits) > digit_limit or abs(exponent) > digit_limit:
        raise ValueError(
            "Quoted numeric value exceeds the supported precision."
        )
    return Fraction(value)


def _annual_budget_value(value, variable, year: str) -> Fraction | None:
    if not _is_numeric(value) and not isinstance(value, str):
        return None
    try:
        return _numeric_budget_value(value, variable)
    except (ValueError, ArithmeticError) as error:
        raise ValueError(
            f"Expected a finite annual amount for `{variable.name}` in {year}."
        ) from error


def _explicit_month_inputs(period_map: dict, year: str):
    for month in range(1, 13):
        key = f"{year}-{month:02d}"
        value = period_map.get(key)
        if value is not None:
            yield key, value


def _explicit_month_values(
    period_map: dict, year: str, variable
) -> list[Fraction]:
    values = []
    for key, value in _explicit_month_inputs(period_map, year):
        try:
            values.append(_numeric_budget_value(value, variable))
        except (ArithmeticError, TypeError, ValueError) as error:
            raise ValueError(
                f"Expected a finite monthly amount for `{variable.name}` in {key}."
            ) from error
    return values


def _check_budget_storage(value, variable) -> None:
    with np.errstate(over="raise", invalid="raise"):
        if not math.isfinite(variable.check_set_value(value)):
            raise ValueError("Expected a finite stored amount.")


def _monthly_budget_share(
    annual_value: Fraction,
    explicit_months: list[Fraction],
    variable,
    year: str,
) -> float:
    remainder = annual_value - sum(explicit_months)
    try:
        share = float(remainder / (12 - len(explicit_months)))
        _check_budget_storage(share, variable)
    except (ArithmeticError, ValueError) as error:
        raise ValueError(
            f"Monthly remainder for `{variable.name}` in {year} "
            "is outside the supported numeric range."
        ) from error
    return share


def _distribute_numeric_year_value(
    period_map: dict, year: str, annual_value: Fraction, variable
) -> None:
    """Subtract explicit overrides and split the remainder across unset months."""
    explicit_months = _explicit_month_values(period_map, year, variable)
    del period_map[year]

    if len(explicit_months) == 12:
        return
    per_unset = _monthly_budget_share(
        annual_value, explicit_months, variable, year
    )
    for month in range(1, 13):
        month_key = f"{year}-{month:02d}"
        if period_map.get(month_key) is None:
            period_map[month_key] = per_unset


def _broadcast_year_value(period_map: dict, year: str, value) -> None:
    """Broadcast a non-numeric annual value (bool/str/enum) to every month.

    Explicit monthly values already in the period map win — partners can
    set a year-wide value and override one month explicitly.
    """
    del period_map[year]
    for month in range(1, 13):
        month_key = f"{year}-{month:02d}"
        if period_map.get(month_key) is None:
            period_map[month_key] = value


def validate_policy_periods(policy_json: Union[dict, None]) -> None:
    """Reject policy period keys that aren't ``start.stop`` instant pairs.

    Every period key in a policy dict must be two dot-separated instants
    (``"2026-01-01.2026-12-31"``), the grammar the core simulation path
    has always enforced. Without this check, looser grammars reach the
    engine and either crash mid-calculation or — on the UK path, whose
    Scenario mechanism accepts bare instants — silently apply the change
    to a single day, returning near-baseline numbers with a 200.

    This lives here, next to the code that consumes the grammar, and runs
    on every ``calculate()`` regardless of caller; the calculate endpoint
    also calls it directly — after all household validation, matching the
    endpoint's historical error precedence — so clients get the message
    unwrapped. Raises ``ValueError`` with a user-safe message on failure.
    """
    if policy_json is None:
        return
    if not isinstance(policy_json, dict):
        raise ValueError("'policy' must be a JSON object")

    for parameter_name, changes in policy_json.items():
        if not isinstance(changes, dict):
            raise ValueError(
                f"'policy.{parameter_name}' must be a JSON object keyed "
                'by "start.stop" period strings'
            )
        for time_period in changes:
            parts = str(time_period).split(".")
            if len(parts) != 2 or not all(
                _is_valid_instant(part) for part in parts
            ):
                raise ValueError(
                    f"Invalid policy period key `{time_period}` for "
                    f"`{parameter_name}`. Expected two dot-separated "
                    'instants, e.g. "2026-01-01.2026-12-31".'
                )


def _is_valid_instant(candidate: str) -> bool:
    try:
        instant(candidate)
    except ValueError:
        return False
    return True


def _cast_bool(value) -> bool:
    """Interpret a JSON-borne reform value as a boolean.

    ``bool("false")`` is True in Python and ``bool(2)`` hides client
    mistakes, so only unambiguous forms are accepted: booleans, the
    numbers 0 and 1, and the strings "true"/"false"/"1"/"0".
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1"):
            return True
        if lowered in ("false", "0"):
            return False
    raise ValueError(
        f"Cannot interpret {value!r} as a boolean parameter value; "
        'use true/false (or "true"/"false").'
    )


class PolicyEngineCountry:
    def __init__(self, country_package_name: str, country_id: str):
        self.country_package_name = country_package_name
        self.country_id = country_id
        self.country_package = importlib.import_module(country_package_name)
        self.tax_benefit_system: TaxBenefitSystem = (
            self.country_package.CountryTaxBenefitSystem()
        )
        # policyengine-uk >= 2.43 replaced its core Simulation subclass
        # with a wrapper that builds its own tax-benefit system, takes
        # reforms as a constructor argument, and decodes enum results to
        # plain string arrays. Route by country id here, once, so every
        # UK-specific accommodation lives in a UK strategy function and
        # all other countries share the standard core path.
        if country_id == "uk":
            self._build_simulation = self._build_simulation_uk
            self._axes_result_values = self._axes_result_values_uk
            self._enum_result_name = self._enum_result_name_uk
        else:
            self._build_simulation = self._build_simulation_standard
            self._axes_result_values = self._axes_result_values_standard
            self._enum_result_name = self._enum_result_name_standard
        self.policyengine_bundle = self.build_policyengine_bundle()
        self.build_metadata()

    def build_policyengine_bundle(self) -> dict:
        return {
            "model_version": COUNTRY_PACKAGE_VERSIONS[self.country_id],
            "data_version": None,
            "dataset": None,
        }

    def build_metadata(self):
        self.metadata = dict(
            status="ok",
            message=None,
            result=dict(
                variables=self.build_variables(),
                parameters=self.build_parameters(),
                entities=self.build_entities(),
                variableModules=self.tax_benefit_system.variable_module_metadata,
                economy_options=self.build_microsimulation_options(),
                current_law_id={
                    "uk": 1,
                    "us": 2,
                    "ca": 3,
                    "ng": 4,
                    "il": 5,
                }[self.country_id],
                basicInputs=self.tax_benefit_system.basic_inputs,
                modelled_policies=self.tax_benefit_system.modelled_policies,
                version=self.policyengine_bundle["model_version"],
            ),
        )

    def build_microsimulation_options(self) -> dict:
        # { region: [{ name: "uk", label: "the UK" }], time_period: [{ name: 2022, label: "2022", ... }] }
        options = dict()
        if self.country_id == "uk":
            region = [
                dict(name="uk", label="the UK"),
                dict(name="eng", label="England"),
                dict(name="scot", label="Scotland"),
                dict(name="wales", label="Wales"),
                dict(name="ni", label="Northern Ireland"),
            ]
            time_period = [
                dict(name=2023, label="2023"),
                dict(name=2024, label="2024"),
                dict(name=2022, label="2022"),
            ]
            options["region"] = region
            options["time_period"] = time_period
        elif self.country_id == "us":
            region = [
                dict(name="us", label="the US"),
                dict(name="enhanced_us", label="the US (enhanced CPS)"),
                dict(name="al", label="Alabama"),
                dict(name="ak", label="Alaska"),
                dict(name="az", label="Arizona"),
                dict(name="ar", label="Arkansas"),
                dict(name="ca", label="California"),
                dict(name="co", label="Colorado"),
                dict(name="ct", label="Connecticut"),
                dict(name="de", label="Delaware"),
                dict(name="dc", label="District of Columbia"),
                dict(name="fl", label="Florida"),
                dict(name="ga", label="Georgia"),
                dict(name="hi", label="Hawaii"),
                dict(name="id", label="Idaho"),
                dict(name="il", label="Illinois"),
                dict(name="in", label="Indiana"),
                dict(name="ia", label="Iowa"),
                dict(name="ks", label="Kansas"),
                dict(name="ky", label="Kentucky"),
                dict(name="la", label="Louisiana"),
                dict(name="me", label="Maine"),
                dict(name="md", label="Maryland"),
                dict(name="ma", label="Massachusetts"),
                dict(name="mi", label="Michigan"),
                dict(name="mn", label="Minnesota"),
                dict(name="ms", label="Mississippi"),
                dict(name="mo", label="Missouri"),
                dict(name="mt", label="Montana"),
                dict(name="ne", label="Nebraska"),
                dict(name="nv", label="Nevada"),
                dict(name="nh", label="New Hampshire"),
                dict(name="nj", label="New Jersey"),
                dict(name="nm", label="New Mexico"),
                dict(name="ny", label="New York"),
                dict(name="nyc", label="New York City"),  # Region, not State
                dict(name="nc", label="North Carolina"),
                dict(name="nd", label="North Dakota"),
                dict(name="oh", label="Ohio"),
                dict(name="ok", label="Oklahoma"),
                dict(name="or", label="Oregon"),
                dict(name="pa", label="Pennsylvania"),
                dict(name="ri", label="Rhode Island"),
                dict(name="sc", label="South Carolina"),
                dict(name="sd", label="South Dakota"),
                dict(name="tn", label="Tennessee"),
                dict(name="tx", label="Texas"),
                dict(name="ut", label="Utah"),
                dict(name="vt", label="Vermont"),
                dict(name="va", label="Virginia"),
                dict(name="wa", label="Washington"),
                dict(name="wv", label="West Virginia"),
                dict(name="wi", label="Wisconsin"),
                dict(name="wy", label="Wyoming"),
            ]
            time_period = [
                dict(name=2023, label="2023"),
                dict(name=2022, label="2022"),
                dict(name=2021, label="2021"),
            ]
            options["region"] = region
            options["time_period"] = time_period
        elif self.country_id == "ca":
            region = [
                dict(name="ca", label="Canada"),
            ]
            time_period = [
                dict(name=2023, label="2023"),
            ]
            options["region"] = region
            options["time_period"] = time_period
        elif self.country_id == "ng":
            region = [
                dict(name="ng", label="Nigeria"),
            ]
            time_period = [
                dict(name=2023, label="2023"),
            ]
            options["region"] = region
            options["time_period"] = time_period
        elif self.country_id == "il":
            region = [
                dict(name="il", label="Israel"),
            ]
            time_period = [
                dict(name=2023, label="2023"),
            ]
            options["region"] = region
            options["time_period"] = time_period
        return options

    def build_variables(self) -> dict:
        variables = self.tax_benefit_system.variables
        variable_data = {}
        for variable_name, variable in variables.items():
            variable_data[variable_name] = {
                "documentation": variable.documentation,
                "entity": variable.entity.key,
                "valueType": variable.value_type.__name__,
                "definitionPeriod": variable.definition_period,
                "name": variable_name,
                "label": variable.label,
                "category": variable.category,
                "unit": variable.unit,
                "moduleName": variable.module_name,
                "indexInModule": variable.index_in_module,
                "isInputVariable": variable.is_input_variable(),
                "defaultValue": (
                    variable.default_value
                    if isinstance(variable.default_value, (int, float, bool))
                    else None
                ),
                "adds": variable.adds,
                "subtracts": variable.subtracts,
                "hidden_input": variable.hidden_input,
            }
            if variable.value_type.__name__ == "Enum":
                variable_data[variable_name]["possibleValues"] = [
                    dict(value=value.name, label=value.value)
                    for value in variable.possible_values
                ]
                variable_data[variable_name]["defaultValue"] = (
                    variable.default_value.name
                )
        return variable_data

    def build_parameters(self) -> dict:
        parameters = self.tax_benefit_system.parameters
        parameter_data = {}
        for parameter in parameters.get_descendants():
            if "gov" != parameter.name[:3]:
                continue
            end_name = parameter.name.split(".")[-1]
            if isinstance(parameter, ParameterScale):
                parameter_data[parameter.name] = {
                    "type": "parameterNode",
                    "parameter": parameter.name,
                    "description": parameter.description,
                    "label": parameter.metadata.get(
                        "label", end_name.replace("_", " ")
                    ),
                }
            elif isinstance(parameter, ParameterScaleBracket):
                bracket_index = int(
                    parameter.name[parameter.name.index("[") + 1 : -1]
                )
                # Set the label to 'first bracket' for the first bracket, 'second bracket' for the second, etc.
                bracket_label = f"bracket {bracket_index + 1}"
                parameter_data[parameter.name] = {
                    "type": "parameterNode",
                    "parameter": parameter.name,
                    "description": parameter.description,
                    "label": parameter.metadata.get("label", bracket_label),
                }
            elif isinstance(parameter, Parameter):
                parameter_data[parameter.name] = {
                    "type": "parameter",
                    "parameter": parameter.name,
                    "description": parameter.description,
                    "label": parameter.metadata.get(
                        "label", end_name.replace("_", " ")
                    ),
                    "unit": parameter.metadata.get("unit"),
                    "period": parameter.metadata.get("period"),
                    "values": {
                        value_at_instant.instant_str: get_safe_json(
                            value_at_instant.value
                        )
                        for value_at_instant in parameter.values_list
                    },
                    "economy": parameter.metadata.get("economy", True),
                    "household": parameter.metadata.get("household", True),
                }
            elif isinstance(parameters, ParameterNode):
                parameter_data[parameter.name] = {
                    "type": "parameterNode",
                    "parameter": parameter.name,
                    "description": parameter.description,
                    "label": parameter.metadata.get(
                        "label", end_name.replace("_", " ")
                    ),
                    "economy": parameter.metadata.get("economy", True),
                    "household": parameter.metadata.get("household", True),
                }
        return parameter_data

    def build_entities(self) -> dict:
        data = {}
        for entity in self.tax_benefit_system.entities:
            entity_data = {
                "plural": entity.plural,
                "label": entity.label,
                "doc": entity.doc,
                "is_person": entity.is_person,
                "key": entity.key,
            }
            if hasattr(entity, "roles"):
                entity_data["roles"] = {
                    role.key: {
                        "plural": role.plural,
                        "label": role.label,
                        "doc": role.doc,
                    }
                    for role in entity.roles
                }
            else:
                entity_data["roles"] = {}
            data[entity.key] = entity_data
        return data

    @staticmethod
    def _cast_reform_value(parameter, value):
        """Cast a reform value to the parameter's value type.

        JSON payloads carry numbers as strings and integers where the
        parameter is a float; core's parameter interpolation needs the
        stored type to be consistent, so coerce explicitly per type. The
        reference type comes from the parameter's most recent non-null
        value (``values_list`` is ordered newest-first; null placeholders
        carry no type information).

        Raises ``ValueError`` when the value cannot be interpreted as the
        parameter's type.
        """
        node_type = next(
            (
                type(known.value)
                for known in parameter.values_list
                if known.value is not None
            ),
            float,
        )
        if node_type is bool:
            return _cast_bool(value)
        if node_type in (int, float):
            # Ints are stored as floats: reform values may be fractional
            # and interpolation expects one numeric type.
            return float(value)
        # Core restricts parameter values to float/int/bool/None/list;
        # lists (and any future type) coerce through their constructor.
        return node_type(value)

    def _cast_reform_values(
        self, reform: Union[dict, None]
    ) -> Union[dict, None]:
        """Validate a policy dict's period keys and cast every value.

        Both simulation builders consume the result: the standard builder
        applies it to a cloned system, and the UK builder routes it
        through a Scenario (which does no casting of its own). Parameter
        paths are resolved against the shared system purely to learn each
        node type; nothing is mutated.

        Called directly, raises ``ValueError`` for malformed period keys
        or uncastable values. The calculate endpoint validates policy
        period keys before entering its calculation handler and returns
        those validation failures as 400 responses. Value-cast failures
        occur inside the calculation handler and therefore surface as 500
        responses, preserving the API's existing behavior.
        """
        if not reform:
            return None

        validate_policy_periods(reform)

        cast: dict = {}
        for parameter_name, changes in reform.items():
            parameter = get_parameter(
                self.tax_benefit_system.parameters, parameter_name
            )
            cast[parameter_name] = {
                time_period: self._cast_reform_value(parameter, value)
                for time_period, value in changes.items()
            }
        return cast

    def _build_simulation_standard(
        self,
        normalized_household: dict,
        reform: Union[dict, None],
    ):
        """Build a core-style Simulation (US, CA, NG, IL).

        Reforms are applied by mutating a clone of the shared system
        before construction, so the shared instance stays pristine for
        concurrent requests.
        """
        system = self.tax_benefit_system
        if reform:
            system = self.tax_benefit_system.clone()
            for parameter_name, changes in reform.items():
                parameter = get_parameter(system.parameters, parameter_name)
                for time_period, value in changes.items():
                    start_instant, end_instant = time_period.split(".")
                    parameter.update(
                        start=instant(start_instant),
                        stop=instant(end_instant),
                        value=value,
                    )
        simulation = self.country_package.Simulation(
            tax_benefit_system=system,
            situation=normalized_household,
        )
        return system, simulation

    def _build_simulation_uk(
        self,
        normalized_household: dict,
        reform: Union[dict, None],
    ):
        """Build a policyengine-uk wrapper-style Simulation.

        The wrapper constructs its own tax-benefit system internally, so
        reforms go in through its Scenario mechanism rather than a mutated
        clone. ``applied_before_data_load`` must be True: the wrapper
        creates structural reforms from parameter values during
        construction, so parameter changes applied afterwards (the
        default for ``Simulation(reform=...)``) never activate the
        structural reforms they gate. Note the wrapper samples those
        trigger parameters at its ``default_input_period``, so a reform
        must cover that instant — not just the calculation period — to
        activate a structural reform.
        """
        scenario = None
        if reform:
            scenario = self.country_package.Scenario.from_reform(reform)
            scenario.applied_before_data_load = True
        simulation = self.country_package.Simulation(
            scenario=scenario,
            situation=normalized_household,
        )
        # The shared system serves variable metadata in the response
        # loop; the wrapper's internal system is the one calculated on.
        return self.tax_benefit_system, simulation

    def _axes_result_values_standard(
        self, result, count_entities: int, entity_index: int, variable
    ) -> list:
        """Reshape an axes-scan result into this entity's value list.

        Decode enum names before reshaping. Keep the existing float cast for
        every other value type so numerical axes results retain their stable
        API representation.
        """
        if variable.value_type == Enum:
            return (
                result.decode_to_str()
                .reshape((-1, count_entities))
                .T[entity_index]
                .tolist()
            )

        values = (
            result.astype(float)
            .reshape((-1, count_entities))
            .T[entity_index]
            .tolist()
        )
        if any(math.isinf(value) for value in values):
            raise ValueError("Infinite value")
        return values

    def _axes_result_values_uk(
        self, result, count_entities: int, entity_index: int, variable
    ) -> list:
        """UK axes results: enums arrive as decoded string arrays.

        The wrapper Simulation decodes enum results before returning, so
        the standard float cast would raise and the axes error handler
        would silently null the slot; return the names instead.
        """
        if variable.value_type == Enum:
            return (
                result.reshape((-1, count_entities)).T[entity_index].tolist()
            )
        return self._axes_result_values_standard(
            result, count_entities, entity_index, variable
        )

    @staticmethod
    def _enum_result_name_standard(result, entity_index: int) -> str:
        return result.decode()[entity_index].name

    @staticmethod
    def _enum_result_name_uk(result, entity_index: int) -> str:
        # The wrapper's calculate() has already decoded enum results to
        # plain string arrays.
        return str(result[entity_index])

    def calculate(
        self,
        household: dict,
        reform: Union[dict, None] = None,
    ):
        reform = self._cast_reform_values(reform)

        # Check the household as it was given: normalizing drops an annual
        # value whose months are all given.
        read_number_inputs(household, self.tax_benefit_system)

        # Hand a normalized copy to the engine so YEAR-keyed inputs on
        # MONTH-defined variables behave like the hosted v1 API instead of
        # being silently dropped (issue #1489). The normalizer deep-copies
        # internally so the original `household` is intact and the response
        # can echo back the partner's keys. It reads only variable
        # metadata, which a parametric reform never changes, so the shared
        # system serves both builders here.
        normalized_household = _normalize_period_keys(
            household, self.tax_benefit_system
        )

        system, simulation = self._build_simulation(
            read_number_inputs(normalized_household, self.tax_benefit_system),
            reform,
        )

        # Independent clone for the response-building loop below, which
        # mutates `household` to fill in computed values. Not related to
        # the normalizer above — that one's already a separate copy.
        household = json.loads(json.dumps(household))

        requested_computations = get_requested_computations(household)

        for (
            entity_plural,
            entity_id,
            variable_name,
            period,
        ) in requested_computations:
            try:
                variable = system.get_variable(variable_name)
                result = simulation.calculate(variable_name, period)
                population = simulation.get_population(entity_plural)
                if "axes" in household:
                    count_entities = len(household[entity_plural])
                    entity_index = 0
                    for _entity_id in household[entity_plural].keys():
                        if _entity_id == entity_id:
                            break
                        entity_index += 1
                    household[entity_plural][entity_id][variable_name][
                        period
                    ] = self._axes_result_values(
                        result, count_entities, entity_index, variable
                    )
                else:
                    entity_index = population.get_index(entity_id)
                    if variable.value_type == Enum:
                        entity_result = self._enum_result_name(
                            result, entity_index
                        )
                    elif variable.value_type is float:
                        entity_result = float(str(result[entity_index]))
                        # Convert infinities to JSON infinities
                        if entity_result == float("inf"):
                            entity_result = "Infinity"
                        elif entity_result == float("-inf"):
                            entity_result = "-Infinity"
                    elif variable.value_type is str:
                        entity_result = str(result[entity_index])
                    else:
                        entity_result = result.tolist()[entity_index]

                    household[entity_plural][entity_id][variable_name][
                        period
                    ] = entity_result
            except Exception as e:
                if "axes" in household:
                    pass
                else:
                    household[entity_plural][entity_id][variable_name][
                        period
                    ] = None
                    print(
                        f"Error computing {variable_name} for {entity_id}: {e}"
                    )

        return household


def get_requested_computations(household: dict):
    """List (entity plural, entity id, variable, period) for each None cell.

    Only dictionaries are walked, so a None inside a list, such as a blank
    field in ``axes``, is not a cell to calculate.
    """
    return [
        (entity_plural, entity_id, variable_name, period)
        for entity_plural, entities in _dict_items(household)
        for entity_id, variables in _dict_items(entities)
        for variable_name, values in _dict_items(variables)
        for period, value in _dict_items(values)
        if value is None
    ]


def _dict_items(value):
    """Return a dictionary's items, or nothing for any other value."""
    return value.items() if isinstance(value, dict) else ()


COUNTRIES = {
    "uk": PolicyEngineCountry("policyengine_uk", "uk"),
    "us": PolicyEngineCountry("policyengine_us", "us"),
    "ca": PolicyEngineCountry("policyengine_canada", "ca"),
    "ng": PolicyEngineCountry("policyengine_ng", "ng"),
    "il": PolicyEngineCountry("policyengine_il", "il"),
}


def validate_country(country_id: str) -> Union[None, Response]:
    """Validate that a country ID is valid. If not, return a 404 response.

    Args:
        country_id (str): The country ID to validate.

    Returns:

    """
    if country_id not in COUNTRIES:
        body = dict(
            status="error",
            message=f"Country {country_id} not found. Available countries are: {', '.join(COUNTRIES.keys())}",
        )
        return Response(json.dumps(body), status=404)
    return None
