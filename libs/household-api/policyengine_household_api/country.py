import importlib
from flask import Response
import json
from policyengine_core.taxbenefitsystems import TaxBenefitSystem
from policyengine_household_api.constants import COUNTRY_PACKAGE_VERSIONS
from typing import Union
from policyengine_household_api.utils.json import get_safe_json
from policyengine_core.parameters import (
    ParameterNode,
    Parameter,
    ParameterScale,
    ParameterScaleBracket,
)
from policyengine_core.parameters import get_parameter
from policyengine_core.model_api import Enum
from policyengine_core.periods import ETERNITY, MONTH, YEAR, instant
from policyengine_core.periods import period as parse_period
from policyengine_core.simulations import (
    SimulationBuilder,
    transform_to_strict_syntax,
)
from policyengine_core.tools import eval_expression
from policyengine_core.variables import QuantityType
import copy
import math
from dataclasses import dataclass
from datetime import date


class CalculationInputError(ValueError):
    """A caller-correctable input error detected during calculation."""


# ---------------------------------------------------------------------------
# Period key parsing
# ---------------------------------------------------------------------------
#
# policyengine-core's `period(value)` is the canonical parser for situation
# period keys. It returns a Period whose `unit` is one of "year" / "month" /
# "day", and raises ValueError on garbage input. The household API only
# distinguishes year vs. month, so we wrap that parser here.


def _parsed_period(period_key: str | int):
    """Return a Period for a string key or integer year, or None on failure.

    Wrapping policyengine-core's parser keeps the rest of this module free
    of regex and gives one place to handle malformed keys (e.g. ``"2026-15"``).
    """
    try:
        return parse_period(period_key)
    except (TypeError, ValueError):
        return None


def _is_year_key(period_key: str) -> bool:
    parsed = _parsed_period(period_key)
    return parsed is not None and parsed.unit == "year"


def _month_key_year(period_key: str) -> str | None:
    """Return the four-digit year if ``period_key`` parses as a month, else None."""
    parsed = _parsed_period(period_key)
    if parsed is None or parsed.unit != "month":
        return None
    return f"{parsed.start.year:04d}"


def _is_numeric(value) -> bool:
    """True for int/float numerics; rejects bool because ``bool`` ⊂ ``int`` in Python."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_finite_number(value: float) -> bool:
    """Check JSON numbers, including integers too large for a float."""
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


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


def _walk_period_maps(household: dict):
    """Yield the location and contents of each variable's period map."""
    for entity_plural, entities in (household or {}).items():
        if entity_plural == "axes" or not isinstance(entities, dict):
            continue
        for entity_id, entity_data in entities.items():
            if not isinstance(entity_data, dict):
                continue
            for variable_name, period_map in entity_data.items():
                if isinstance(period_map, dict):
                    yield entity_plural, entity_id, variable_name, period_map


def _walk_variable_slots(household: dict, system):
    """Yield period maps for variables recognized by the system."""
    for (
        entity_plural,
        entity_id,
        variable_name,
        period_map,
    ) in _walk_period_maps(household):
        variable = system.variables.get(variable_name)
        if variable is not None:
            yield _VariableSlot(
                entity_plural=entity_plural,
                entity_id=entity_id,
                variable_name=variable_name,
                variable=variable,
                period_map=period_map,
            )


def validate_numeric_input_strings(household: dict, system) -> None:
    """Reject bad expressions and non-finite values before model conversion."""
    for slot in _walk_variable_slots(household, system):
        if slot.variable.value_type not in (int, float):
            continue
        for period_key, value in slot.period_map.items():
            if not isinstance(value, str):
                continue
            location = (
                f"household.{slot.entity_plural}.{slot.entity_id}."
                f"{slot.variable_name}.{period_key}"
            )
            try:
                # Core evaluates even numeric-looking strings such as "0012".
                number = float(eval_expression(value))
            except (
                ArithmeticError,
                AttributeError,
                LookupError,
                NotImplementedError,
                SyntaxError,
                TypeError,
                ValueError,
            ) as error:
                raise CalculationInputError(
                    f"Invalid numeric expression for `{location}`."
                ) from error
            if not math.isfinite(number):
                raise CalculationInputError(
                    f"`{location}` must be a finite number."
                )


# ---------------------------------------------------------------------------
# Period-key validation
# ---------------------------------------------------------------------------


def _can_calculate_period(period, variable) -> bool:
    definition = variable.definition_period
    if definition == ETERNITY:
        return True
    if definition == MONTH and period.unit == YEAR:
        return True
    if definition == YEAR and period.unit == MONTH:
        return period.size == 1 or variable.quantity_type == QuantityType.STOCK
    return period.unit == definition and period.size == 1


def validate_period_keys(household: dict, system) -> None:
    """Reject unparseable keys and incompatible output periods.

    policyengine-core's ``period()`` raises on malformed strings; without
    this check the engine would silently ignore the slot and the partner
    would see a confusing zero. Surfacing it as a 400 with the offending
    key gives them an explicit signal. Pydantic doesn't validate
    period-key strings today, so this is the single defensive checkpoint.
    """
    for slot in _walk_variable_slots(household, system):
        for period_key, value in slot.period_map.items():
            parsed = _parsed_period(period_key)
            if parsed is None or parsed.size < 1:
                duration = (
                    "" if parsed is None else " with a positive duration"
                )
                raise ValueError(
                    f"Invalid period key `{period_key}` for "
                    f"`{slot.variable_name}` on "
                    f"`{slot.entity_plural}/{slot.entity_id}`. "
                    f'Expected a year (e.g. "2026") or a month '
                    f'(e.g. "2026-01"){duration}.'
                )
            if value is None and not _can_calculate_period(
                parsed, slot.variable
            ):
                raise ValueError(
                    f"Period `{period_key}` is incompatible with "
                    f"`{slot.variable_name}` on "
                    f"`{slot.entity_plural}/{slot.entity_id}` "
                    f"(defined per {slot.variable.definition_period})."
                )


# ---------------------------------------------------------------------------
# Period-shape warnings
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PartialMonthlyInputWarning:
    """Partial-month input on a MONTH-defined variable, paired with an
    annual output request on another MONTH-defined variable for the same
    year. The unset months read the engine's fallback (often 0, sometimes
    a formula-derived value) and silently inflate the annual sum.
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
            f"for {self.year}, those fallback values are summed into the annual "
            f"total and may not match what you intended. To get an accurate "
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
      the engine's fallback (often 0, sometimes a formula-derived value)
      and silently inflate the annual sum.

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
            if value is None:
                # Annual nulls on MONTH vars arm the missing-month
                # hazard. YEAR-defined vars don't have months.
                if is_month_var and _is_year_key(period_key):
                    annual_month_output_years.add(period_key)
                continue
            if not is_month_var:
                continue
            if _is_year_key(period_key):
                years_with_year_input.add(
                    (
                        slot.variable_name,
                        slot.entity_plural,
                        slot.entity_id,
                        period_key,
                    )
                )
                continue
            year = _month_key_year(period_key)
            if year is None:
                continue
            parsed = _parsed_period(period_key)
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
# year values broadcast to the unset months unchanged. If the explicit
# monthlies sum to more than the annual total, ``validate_period_budgets``
# rejects the request with a 400 (matching the ``ValueError("Inconsistent
# input...")`` that OpenFisca raises in the same situation).


def _is_numeric_value_type(variable) -> bool:
    """True iff the variable's value_type is int or float (excluding bool)."""
    vt = variable.value_type
    return vt in (int, float)


def validate_period_budgets(household: dict, system) -> None:
    """Reject requests where all 12 monthly inputs disagree with the annual.

    For numeric MONTH-defined variables, partners may send both a year key
    (the annual total) and one or more monthly overrides. policyengine-core's
    ``set_input_divide_by_period`` raises ``ValueError("Inconsistent input")``
    in exactly one situation: every month of the year is explicit AND the
    sum of those monthlies doesn't match the annual total. Partial-month
    overrides (any number from 0 to 11 explicit months) are silently
    accepted and the remainder is distributed across the unset months,
    even when the remainder is negative. We mirror that exact rule so
    partner integrations match v1 byte-for-byte.
    """
    for slot in _walk_variable_slots(household, system):
        if slot.variable.definition_period != "month":
            continue
        if not _is_numeric_value_type(slot.variable):
            continue
        _check_year_budget(
            period_map=slot.period_map,
            variable_name=slot.variable_name,
            entity_plural=slot.entity_plural,
            entity_id=slot.entity_id,
        )


def _check_year_budget(
    period_map: dict,
    variable_name: str,
    entity_plural: str,
    entity_id: str,
) -> None:
    for period_key, value in list(period_map.items()):
        if not _is_year_key(period_key):
            continue
        if not _is_numeric(value):
            continue
        year = period_key
        explicit_months: dict[int, float] = {}
        for inner_key, inner_value in period_map.items():
            if _month_key_year(inner_key) != year:
                continue
            if not _is_numeric(inner_value):
                continue
            month = _parsed_period(inner_key).start.month
            explicit_months[month] = float(inner_value)
        # v1 raises only when every month is explicit and the sum
        # disagrees with the annual; partial monthlies are silently
        # distributed (even if the remainder is negative).
        if len(explicit_months) < 12:
            continue
        explicit_sum = sum(explicit_months.values())
        if explicit_sum != float(value):
            raise ValueError(
                f"Inconsistent input: monthly values for `{variable_name}` on "
                f"`{entity_plural}/{entity_id}` in {year} sum to "
                f"{explicit_sum}, which doesn't match the annual total {value}."
            )


def _normalize_period_keys(household: dict, system) -> dict:
    """Return a deep-copied household with YEAR-keyed inputs expanded to months.

    policyengine-core's ``Simulation(situation=...)`` silently drops a year-
    period assignment on a MONTH-defined variable (see issue #1489). The
    hosted v1 API distributes the annual value across the year so partners
    get a sensible answer. To match that behavior, this normalizer walks the
    situation, looks up each variable's ``definition_period``, and rewrites
    YEAR-keyed values for MONTH-defined variables before the engine sees them.

    Behavior per value type:

    - **numeric**: the year value is treated as the annual total. Any
      explicit monthly values for the same year are preserved (they
      override that month) and the remainder ``V − sum(explicit)`` is
      split evenly across the unset months as a raw float — matches
      v1's ``163.63637``-style emission. Rounding here would introduce
      drift the engine sums back differently.
    - **boolean / string / enum**: the year value is broadcast unchanged
      to the unset months. Explicit monthly values still override.
    - **null (output request)**: the YEAR key is left alone so the engine
      returns the annual sum across the 12 monthly values.

    The original household is never mutated, so the response can echo the
    partner's keys verbatim.
    """
    normalized = copy.deepcopy(household)
    for slot in _walk_variable_slots(normalized, system):
        if slot.variable.definition_period != "month":
            continue
        _expand_year_keys_in_place(slot.period_map, slot.variable)
    return normalized


def _expand_year_keys_in_place(period_map: dict, variable) -> None:
    is_numeric = _is_numeric_value_type(variable)
    for period_key in list(period_map.keys()):
        if not _is_year_key(period_key):
            continue
        value = period_map[period_key]
        if value is None:
            # Output request — keep the YEAR key so the engine sums the months.
            continue
        year = period_key
        if is_numeric and _is_numeric(value):
            _distribute_numeric_year_value(period_map, year, float(value))
        else:
            _broadcast_year_value(period_map, year, value)


def _distribute_numeric_year_value(
    period_map: dict, year: str, annual_value: float
) -> None:
    """Distribute an annual numeric V across the 12 months of ``year``.

    Explicit monthly values for the same year are preserved (the partner
    is overriding that month). The remainder ``V − sum(explicit)`` is
    split evenly across the unset months as a raw float, matching the
    hosted v1 API and OpenFisca's ``set_input_divide_by_period`` —
    including the case where the remainder is negative (sum of explicit
    months > annual). ``validate_period_budgets`` only rejects the
    fully-explicit-12-months case where sum != annual; partial monthlies
    are silently distributed even if that pushes the unset months
    negative, exactly like v1.
    """
    explicit_months: dict[int, float] = {}
    for inner_key, inner_value in period_map.items():
        if _month_key_year(inner_key) != year:
            continue
        if not _is_numeric(inner_value):
            continue
        month = _parsed_period(inner_key).start.month
        explicit_months[month] = float(inner_value)

    unset_count = 12 - len(explicit_months)
    if unset_count <= 0:
        # All 12 months are explicit. validate_period_budgets has already
        # confirmed they sum to == annual_value, so just remove the YEAR key.
        del period_map[year]
        return

    remainder = annual_value - sum(explicit_months.values())
    per_unset = remainder / unset_count
    del period_map[year]
    for month in range(1, 13):
        month_key = f"{year}-{month:02d}"
        if month in explicit_months:
            continue
        # Overwrite missing slots and None (output-request) slots; explicit
        # non-null monthly inputs are already in `explicit_months` so this
        # branch only fires for unset / null slots.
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


def _is_missing_prerequisite(error: ValueError, variable) -> bool:
    """Match Core's 'Variable X requires Y to be requested first.' prefix."""
    prerequisite = variable.requires_computation_after
    return prerequisite is not None and str(error).startswith(
        f"Variable {variable.name} requires {prerequisite} "
        "to be requested first."
    )


MAX_AXES_ENTRIES = 10
MAX_AXES_COUNT = 100
MAX_AXES_POINTS = MAX_AXES_COUNT**2

# Submitted dimension path -> submitted axis path -> axis specification.
AxisDimensions = dict[str, dict[str, dict]]


def axis_dimensions(household: dict, *, exclude=()) -> AxisDimensions:
    """Keep the submitted dimension and axis paths when skipping removed names."""
    axes = household.get("axes")
    if axes is None:
        return {}
    if not isinstance(axes, list):
        raise CalculationInputError("'axes' must be a list")

    dimensions = {}
    for i, entry in enumerate(axes):
        # Axes in one list vary in parallel. Separate dimensions cross.
        dimension_path = f"axes[{i}]"
        dimension = entry if isinstance(entry, list) else [entry]
        if not dimension:
            raise CalculationInputError(
                f"'{dimension_path}' must contain at least one axis"
            )
        retained = {}
        for j, axis in enumerate(dimension):
            path = dimension_path
            if isinstance(entry, list):
                path += f"[{j}]"
            if not isinstance(axis, dict):
                raise CalculationInputError(
                    f"'{path}' must be an object or list of objects"
                )
            name = axis.get("name")
            if not isinstance(name, str) or not name:
                raise CalculationInputError(
                    f"'{path}.name' must be a non-empty string"
                )
            if name not in exclude:
                retained[path] = axis
        if retained:
            dimensions[dimension_path] = retained
    _normalize_axis_counts(dimensions)
    return dimensions


def _validate_axis_count(axis: dict, path: str) -> int:
    count = axis.get("count")
    field = f"'{path}.count'"
    if count is None:
        raise CalculationInputError(f"{field} is required")
    if not (
        type(count) is int
        or (isinstance(count, float) and count.is_integer())
        or (
            isinstance(count, str)
            and count.isascii()
            and count.lstrip("+-").isdigit()
        )
    ):
        raise CalculationInputError(f"{field} must be an integer")
    try:
        count_int = int(count)
    except (TypeError, ValueError, OverflowError) as error:
        raise CalculationInputError(f"{field} must be an integer") from error
    if not 1 <= count_int <= MAX_AXES_COUNT:
        raise CalculationInputError(
            f"{field} must be between 1 and {MAX_AXES_COUNT}; got {count_int}"
        )
    # Preserve the range error for signed counts without accepting "+2".
    if isinstance(count, str) and count.startswith("+"):
        raise CalculationInputError(f"{field} must be an integer")
    return count_int


def _normalize_axis_counts(dimensions: AxisDimensions) -> None:
    """Check retained counts early without changing the submitted axes."""
    if len(dimensions) > MAX_AXES_ENTRIES:
        raise CalculationInputError(
            f"'axes' may contain at most {MAX_AXES_ENTRIES} entries; "
            f"got {len(dimensions)}"
        )

    scan_points = 1
    for dimension_path, dimension in dimensions.items():
        parallel_counts = set()
        for path, axis in dimension.items():
            count = _validate_axis_count(axis, path)
            dimension[path] = dict(axis, count=count)
            parallel_counts.add(count)
        if len(parallel_counts) != 1:
            raise CalculationInputError(
                f"Parallel axes in '{dimension_path}' must have the same count"
            )
        scan_points *= parallel_counts.pop()

    if scan_points > MAX_AXES_POINTS:
        raise CalculationInputError(
            f"'axes' may generate at most {MAX_AXES_POINTS} scan points; "
            f"got {scan_points}"
        )


def _axis_entity_count(household: dict, system, entity) -> int:
    """Mirror SimulationBuilder's population size before expand_axes()."""
    people = household.get(system.person_entity.plural, {})
    if entity.is_person:
        return len(people)
    groups = household.get(entity.plural)
    if not isinstance(groups, dict):
        return 1  # Core puts everyone in one default group.

    # With explicit groups, Core adds a group for each unassigned person.
    unassigned = set(map(str, people))
    for group in groups.values():
        if not isinstance(group, dict):
            continue
        for role in entity.roles:
            members = transform_to_strict_syntax(
                group.get(role.plural or role.key, [])
            )
            if isinstance(members, list):
                unassigned.difference_update(
                    member for member in members if isinstance(member, str)
                )
    return len(groups) + len(unassigned)


def _normalize_axis(axis: dict, path: str, variable) -> dict:
    for bound in ("min", "max"):
        value = axis.get(bound)
        if not _is_numeric(value) or not is_finite_number(value):
            raise CalculationInputError(
                f"'{path}.{bound}' must be a finite number"
            )
    if type(axis.get("index", 0)) is not int:
        raise CalculationInputError(f"'{path}.index' must be an integer")

    # Core writes the literal period but reads str(period(key)).
    spec = dict(axis)
    if "period" in axis:
        parsed = _parsed_period(axis["period"])
        if (
            parsed is None
            or isinstance(axis["period"], bool)
            or parsed.size < 1
            or not _can_calculate_period(parsed, variable)
            or _parsed_period(str(parsed)) is None
        ):
            raise CalculationInputError(f"Invalid period for '{path}.period'")
        spec["period"] = str(parsed)
    return spec


def normalize_axes(
    household: dict,
    system,
    default_period=None,
    *,
    dimensions: AxisDimensions | None = None,
) -> list[list[dict]]:
    """Validate retained axes and build Core's nested copy for all callers."""
    if dimensions is None:
        dimensions = axis_dimensions(household)
    if not dimensions:
        return []
    builder = SimulationBuilder()
    situation = builder.explicit_singular_entities(system, household)
    situation = system.preprocess_situation(
        copy.deepcopy(situation), default_period
    )
    entity_counts = {}
    normalized = []
    targets = set()
    for dimension_path, dimension in dimensions.items():
        parallel = []
        entity = None
        for path, axis in dimension.items():
            name = axis["name"]
            variable = system.variables.get(name)
            if variable is None:
                raise CalculationInputError(
                    f"Unknown variable `{name}` on {path}"
                )
            # Core uses the first axis's entity count as the stride for all.
            if entity is not None and variable.entity.key != entity:
                raise CalculationInputError(
                    f"Parallel axes in '{dimension_path}' must have "
                    "the same entity type"
                )
            entity = variable.entity.key
            spec = _normalize_axis(axis, path, variable)
            period = str(spec.get("period", default_period))
            index = spec.get("index", 0)
            if entity not in entity_counts:
                entity_counts[entity] = _axis_entity_count(
                    situation, system, variable.entity
                )
            if not 0 <= index < entity_counts[entity]:
                raise CalculationInputError(
                    f"'{path}.index' must be at least 0 and less than "
                    f"{entity_counts[entity]}; got {index}"
                )
            target = (name, period, index)
            if target in targets:
                raise CalculationInputError(
                    f"Duplicate axis target at '{path}' for `{name}`, "
                    f"period {period}, index {index}"
                )
            targets.add(target)
            parallel.append(spec)
        normalized.append(parallel)
    return normalized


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
            message = (
                f"Policy parameter `{parameter.name}` must be a finite number."
            )
            try:
                number = float(value)
            except OverflowError as error:
                raise CalculationInputError(message) from error
            if not math.isfinite(number):
                raise CalculationInputError(message)
            return number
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
        those validation failures and non-finite numeric values as 400
        responses. Other value-cast failures still surface as 500 responses.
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
        """Reshape an axes-scan result into this entity's value list."""
        if variable.value_type == Enum:
            result = result.decode_to_str()
        elif variable.value_type is str:
            result = result.astype(str)
        elif variable.value_type is not date:
            result = result.astype(float)

        values = result.reshape((-1, count_entities)).T[entity_index].tolist()
        if variable.value_type in (Enum, str):
            return values
        if variable.value_type is date:
            return [_json_result_date(value) for value in values]
        return [_json_result_float(value) for value in values]

    def _axes_result_values_uk(
        self, result, count_entities: int, entity_index: int, variable
    ) -> list:
        """UK axes results: enums arrive as decoded string arrays.

        The wrapper Simulation decodes enum results before returning.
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

    @property
    def default_input_period(self):
        return getattr(
            self.country_package.Simulation, "default_input_period", None
        )

    def calculate(
        self,
        household: dict,
        reform: Union[dict, None] = None,
        *,
        _normalized_axes: list[list[dict]] | None = None,
    ):
        # HTTP validates before policy checks, while direct callers start here.
        axes = _normalized_axes
        if axes is None:
            axes = normalize_axes(
                household, self.tax_benefit_system, self.default_input_period
            )
        reform = self._cast_reform_values(reform)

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
        if axes:
            normalized_household["axes"] = axes
        elif normalized_household.get("axes") is None:
            normalized_household.pop("axes", None)

        system, simulation = self._build_simulation(
            normalized_household, reform
        )

        # Independent clone for the response-building loop below, which
        # mutates `household` to fill in computed values. Not related to
        # the normalizer above — that one's already a separate copy.
        household = json.loads(json.dumps(household))

        requested_computations = get_requested_computations(household)
        scan_points = (
            math.prod(dimension[0]["count"] for dimension in axes)
            if simulation.has_axes
            else 1
        )

        for (
            entity_plural,
            entity_id,
            variable_name,
            period,
        ) in requested_computations:
            variable = system.get_variable(variable_name)
            try:
                result = simulation.calculate(variable_name, period)
            except ValueError as error:
                if _is_missing_prerequisite(error, variable):
                    raise CalculationInputError(
                        f"`{variable_name}` requires "
                        f"`{variable.requires_computation_after}` "
                        "to be requested first."
                    ) from error
                raise
            entities = household[entity_plural]
            population = simulation.get_population(entity_plural)
            if household.get("axes") is not None:
                # Core appends the scan point index to each expanded ID.
                first_id = (
                    f"{entity_id}0" if simulation.has_axes else entity_id
                )
                entity_index = population.get_index(first_id)
                entity_result = self._axes_result_values(
                    result,
                    population.count // scan_points,
                    entity_index,
                    variable,
                )
            else:
                entity_index = population.get_index(entity_id)
                if variable.value_type == Enum:
                    entity_result = self._enum_result_name(
                        result, entity_index
                    )
                elif variable.value_type is float:
                    entity_result = _json_result_float(
                        float(str(result[entity_index]))
                    )
                elif variable.value_type is str:
                    entity_result = str(result[entity_index])
                else:
                    entity_result = result.tolist()[entity_index]
                    if variable.value_type is date:
                        entity_result = _json_result_date(entity_result)

            entities[entity_id][variable_name][period] = entity_result

        return household


def _json_result_float(value: float) -> float | str | None:
    if math.isnan(value):
        return None
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    return value


def _json_result_date(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def get_requested_computations(household: dict):
    return [
        (entity_plural, entity_id, variable_name, period)
        for entity_plural, entity_id, variable_name, period_map in _walk_period_maps(
            household
        )
        for period, value in period_map.items()
        if value is None
    ]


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
