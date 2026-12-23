"""Read a household's inputs by the period each key names.

A period can be written several ways (``"2026"`` and ``"year:2026"``), and a
monthly variable takes a yearly value. This module gives policyengine-core one
spelling for each period and twelve monthly values for each yearly one, so its
own splitting, which mixes up the people in a household, never runs
(PolicyEngine/policyengine-core#810 and #811).

It also finds the inputs the API cannot use, and those it accepts today but
will refuse in a later release, which come back as warnings.
"""

import copy
import math
from dataclasses import dataclass, field
from decimal import Decimal

import numpy as np
from policyengine_core.periods import period as parse_period

from policyengine_household_api.utils.number_inputs import parse_number_text

MONTHS_PER_YEAR = 12
# Partners round each month to the cent, so twelve of them can be half a cent
# each away from the annual total.
ANNUAL_TOTAL_TOLERANCE = Decimal("0.06")
_LARGEST_FLOAT = float(np.finfo(np.float32).max)
_INTEGER_RANGE = np.iinfo(np.int32)
_ACCEPTED_KEYS = {
    "year": 'a calendar year, such as "2026"',
    "month": 'a calendar month, such as "2026-01", or a calendar year',
    "day": 'a day, such as "2026-01-15"',
    "eternity": '"ETERNITY" or one calendar year',
}


# ---------------------------------------------------------------------------
# Periods
# ---------------------------------------------------------------------------


def read_period(period_key):
    """Return the Period a key names, or None if it doesn't name one."""
    try:
        return parse_period(period_key)
    except (TypeError, ValueError):
        return None


def is_calendar_period(period) -> bool:
    """True for one calendar year, one calendar month or one day."""
    if period.unit == "eternity":
        return False
    if period.size != 1 or (period.unit != "day" and period.start.day != 1):
        return False
    return period.unit != "year" or period.start.month == 1


def _is_calendar_year(period) -> bool:
    return period.unit == "year" and is_calendar_period(period)


def _month_keys(year: int) -> list[str]:
    return [f"{year:04d}-{month:02d}" for month in range(1, 13)]


def _takes_input_period(variable, period) -> bool:
    if variable.definition_period == "eternity":
        return period.unit == "eternity" or _is_calendar_year(period)
    units = {
        "year": ("year",),
        "month": ("month", "year"),
        "day": ("day",),
    }.get(variable.definition_period, (period.unit,))
    return period.unit in units and is_calendar_period(period)


def _gives_output_period(variable, period) -> bool:
    """Whether a variable can be calculated for a period.

    A monthly variable adds up its months over any run of them, such as a
    fiscal year. A yearly one has no inputs over other twelve-month periods.
    """
    if variable.definition_period == "year":
        return period.unit in ("year", "month") and is_calendar_period(period)
    if variable.definition_period == "month":
        return period.unit in ("year", "month") and period.size >= 1
    return True


# ---------------------------------------------------------------------------
# Household walk
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VariableSlot:
    """One variable's values, by period, on one entity instance.

    ``period_map`` is the household's own dictionary, so changing it changes
    the household.
    """

    entity_plural: str
    entity_id: str
    variable_name: str
    variable: object
    period_map: dict

    @property
    def location(self) -> str:
        return f"{self.entity_plural}/{self.entity_id}/{self.variable_name}"

    def inputs(self) -> list[tuple[str, object, object]]:
        """Return each (key, period, value) that isn't an output request."""
        return [
            (key, read_period(key), value)
            for key, value in self.period_map.items()
            if value is not None
        ]


def walk_variable_slots(household: dict, system):
    """Yield a ``VariableSlot`` for every (entity, variable) period map.

    Skips the top-level ``axes`` list, any non-dict value, and any variable
    name the system doesn't recognize, which is refused before this runs.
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
                yield VariableSlot(
                    entity_plural=entity_plural,
                    entity_id=entity_id,
                    variable_name=variable_name,
                    variable=variable,
                    period_map=period_map,
                )


def _is_number_variable(variable) -> bool:
    return variable.value_type in (int, float)


def _is_shared_across_months(variable) -> bool:
    """Whether a yearly value is a total to share, not a value to copy."""
    rule = variable.set_input
    return _is_number_variable(variable) and (
        rule is None or rule.__name__ == "set_input_divide_by_period"
    )


def _is_copied_to_months(variable) -> bool:
    """Whether every month takes the yearly value itself."""
    rule = variable.set_input
    if rule is None:
        return not _is_number_variable(variable)
    return rule.__name__ == "set_input_dispatch_by_period"


def _as_number(value):
    """Return the number a value writes, or None for any other value."""
    if isinstance(value, str):
        return parse_number_text(value)
    return value if isinstance(value, (int, float)) else None


# ---------------------------------------------------------------------------
# Inputs the API refuses
# ---------------------------------------------------------------------------


def validate_period_keys(household: dict, system) -> None:
    """Raise ``ValueError`` for a key or an entity the engine cannot use."""
    for slot in walk_variable_slots(household, system):
        owner = slot.variable.entity.plural
        if owner != slot.entity_plural:
            raise ValueError(
                f"Variable `{slot.variable_name}` belongs on `{owner}`, not "
                f"on `{slot.entity_plural}/{slot.entity_id}`."
            )
        for key, value in slot.period_map.items():
            period = read_period(key)
            if period is None or (
                value is not None and not _can_store(slot.variable, period)
            ):
                raise ValueError(
                    f"Invalid period key `{key}` for `{slot.variable_name}` "
                    f"on `{slot.entity_plural}/{slot.entity_id}`. Expected "
                    f"{_ACCEPTED_KEYS[slot.variable.definition_period]}."
                )


def _can_store(variable, period) -> bool:
    """Whether the engine stores an input for ``period`` without an error."""
    if variable.definition_period in ("year", "month"):
        return period.unit not in ("day", "eternity")
    return True


def validate_number_values(household: dict, system) -> None:
    """Raise ``ValueError`` for a value a number variable cannot hold.

    ``read_number_inputs`` has refused text that isn't a number. This refuses
    lists and objects, and integers outside the model's range.
    """
    for slot in walk_variable_slots(household, system):
        if not _is_number_variable(slot.variable):
            continue
        for key, _, value in slot.inputs():
            number = _as_number(value)
            location = f"`{slot.location}/{key}`"
            if number is None:
                raise ValueError(f"Value at {location} must be a number.")
            if slot.variable.value_type is int and not (
                _INTEGER_RANGE.min <= number <= _INTEGER_RANGE.max
            ):
                raise ValueError(
                    f"Value at {location} must be between "
                    f"{_INTEGER_RANGE.min} and {_INTEGER_RANGE.max}."
                )


def validate_period_budgets(household: dict, system) -> None:
    """Raise ``ValueError`` when twelve monthly inputs contradict the annual.

    With fewer explicit months, the rest of the annual total is shared across
    the others, even when it is negative. Only a full year of months can
    disagree with the total, and by more than rounding each to the cent
    explains.
    """
    for slot in walk_variable_slots(household, system):
        if slot.variable.definition_period != "month" or (
            not _is_shared_across_months(slot.variable)
        ):
            continue
        inputs = _inputs_by_period(slot)
        for key, annual_value in inputs.items():
            period = read_period(key)
            if period is None or not _is_calendar_year(period):
                continue
            months = [
                inputs[month_key]
                for month_key in _month_keys(period.start.year)
                if month_key in inputs
            ]
            if len(months) < MONTHS_PER_YEAR or not _all_finite(
                [annual_value, *months]
            ):
                continue
            monthly_total = sum(map(_decimal, months))
            difference = abs(monthly_total - _decimal(annual_value))
            if difference > ANNUAL_TOTAL_TOLERANCE:
                raise ValueError(
                    f"Inconsistent input: monthly values for "
                    f"`{slot.variable_name}` on "
                    f"`{slot.entity_plural}/{slot.entity_id}` in {key} sum to "
                    f"{monthly_total}, which doesn't match the annual total "
                    f"{annual_value}."
                )


# ---------------------------------------------------------------------------
# Inputs a later release will refuse
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FutureRefusalWarning:
    """Something accepted today that a later release will refuse."""

    location: str
    problem: str

    @property
    def message(self) -> str:
        return (
            f"{self.location} {self.problem} This request was calculated, "
            "but it will be refused in a later release."
        )


def detect_future_refusals(
    household: dict, system
) -> list[FutureRefusalWarning]:
    """Return a warning for each input or output a later release refuses."""
    warnings = []
    for slot in walk_variable_slots(household, system):
        for location, problem in (
            *_period_problems(slot),
            *_repeated_period_problems(slot),
            *_number_problems(slot),
        ):
            warnings.append(FutureRefusalWarning(f"`{location}`", problem))
    return warnings


def _period_problems(slot: VariableSlot):
    unit = slot.variable.definition_period
    for key, value in slot.period_map.items():
        period = read_period(key)
        if period is None:
            continue
        if value is None:
            if not _gives_output_period(slot.variable, period):
                yield (
                    f"{slot.location}/{key}",
                    f"asks for a period `{slot.variable_name}` doesn't give: "
                    f"it is defined per {unit}. Ask for a calendar year or "
                    "a calendar month.",
                )
        elif not _takes_input_period(slot.variable, period):
            yield (
                f"{slot.location}/{key}",
                f"isn't a period `{slot.variable_name}` takes, so its value "
                "may not count for the calendar year. Use "
                f"{_ACCEPTED_KEYS[unit]}.",
            )


def _repeated_period_problems(slot: VariableSlot):
    keys_by_period: dict[str, list[tuple[str, object]]] = {}
    is_eternal = slot.variable.definition_period == "eternity"
    for key, period, value in slot.inputs():
        name = "ETERNITY" if is_eternal else str(period or key)
        keys_by_period.setdefault(name, []).append((key, value))
    for keyed_values in keys_by_period.values():
        *_, (last_key, last_value) = keyed_values
        others = [
            key
            for key, value in keyed_values[:-1]
            if not _same_value(slot.variable, value, last_value)
        ]
        if others:
            spellings = ", ".join(f"`{key}`" for key in (*others, last_key))
            yield (
                slot.location,
                f"has different values for one period, under {spellings}. "
                f"The value under `{last_key}` was used.",
            )


def _same_value(variable, first, second) -> bool:
    if _is_number_variable(variable):
        return _as_number(first) == _as_number(second)
    return first == second


def _number_problems(slot: VariableSlot):
    if not _is_number_variable(slot.variable):
        return
    for key, _, value in slot.inputs():
        location = f"{slot.location}/{key}"
        if isinstance(value, bool):
            yield (location, "must be a number, but it is true or false.")
            continue
        number = _as_number(value)
        if number is None:
            continue
        if slot.variable.value_type is int:
            if number != int(number):
                yield (
                    location,
                    "must be a whole number. Its decimal part was dropped.",
                )
        elif not abs(number) <= _LARGEST_FLOAT:
            yield (location, "is too large for the model to store.")


# ---------------------------------------------------------------------------
# Partial years
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PartialMonthlyInputWarning:
    """Some months of a year-long output have an input and others have none.

    The unset months read the engine's fallback (often 0, sometimes a
    formula-derived value), which changes the output's total. ``year`` is the
    output's period, which can be a fiscal year or several years.
    """

    variable: str
    entity_plural: str
    entity_id: str
    year: str
    months_set: tuple[int, ...]
    month_keys: tuple[str, ...] = field(default=(), compare=False)
    month_count: int = MONTHS_PER_YEAR

    @property
    def message(self) -> str:
        sample = ", ".join(self.month_keys[:3])
        if len(self.month_keys) > 3:
            sample += ", ..."
        missing = self.month_count - len(self.months_set)
        return (
            f"`{self.variable}` on `{self.entity_plural}/{self.entity_id}` was keyed "
            f"for {len(self.months_set)} of {self.month_count} months in "
            f"{self.year} ({sample}); "
            f"the remaining {missing} months will read the engine's "
            f"fallback value (often 0, sometimes a formula-derived value), "
            f"not the value you set. Because an output is requested "
            f"for {self.year}, those fallback values can change it. To get an "
            f"accurate figure, either send a yearly key for each calendar "
            f"year or set every monthly key."
        )


def detect_period_warnings(
    household: dict, system
) -> list[PartialMonthlyInputWarning]:
    """Warn about year-long outputs that cover months with no input.

    An output of any monthly variable counts, because it can depend on any
    other. Periods are compared, not keys, so ``"year:2026"`` is 2026.
    """
    output_periods = {}
    monthly_slots = []
    for slot in walk_variable_slots(household, system):
        if slot.variable.definition_period != "month":
            continue
        monthly_slots.append(slot)
        for key, value in slot.period_map.items():
            period = read_period(key)
            if value is None and period is not None and period.unit == "year":
                output_periods[str(period)] = period

    warnings = []
    for slot in monthly_slots:
        months_set = set()
        months_covered = set()
        for _, period, _value in slot.inputs():
            if period is None or period.unit not in ("month", "year"):
                continue
            months = _months_of(period)
            months_covered.update(months)
            if period.unit == "month":
                months_set.update(months)
        for name, output_period in output_periods.items():
            output_months = _months_of(output_period)
            set_here = [
                month for month in output_months if month in months_set
            ]
            if not set_here or months_covered.issuperset(output_months):
                continue
            covered = [
                month for month in output_months if month in months_covered
            ]
            warnings.append(
                PartialMonthlyInputWarning(
                    variable=slot.variable_name,
                    entity_plural=slot.entity_plural,
                    entity_id=slot.entity_id,
                    year=name,
                    months_set=tuple(
                        month % MONTHS_PER_YEAR + 1 for month in covered
                    ),
                    month_keys=tuple(map(_month_key, covered)),
                    month_count=len(output_months),
                )
            )
    return warnings


def _months_of(period) -> list[int]:
    """Return each month in a period, counted from year 0."""
    first = period.start.year * MONTHS_PER_YEAR + period.start.month - 1
    months = period.size * (MONTHS_PER_YEAR if period.unit == "year" else 1)
    return list(range(first, first + months))


def _month_key(month: int) -> str:
    year, month_index = divmod(month, MONTHS_PER_YEAR)
    return f"{year:04d}-{month_index + 1:02d}"


# ---------------------------------------------------------------------------
# What the engine receives
# ---------------------------------------------------------------------------


def normalize_period_keys(household: dict, system) -> dict:
    """Return a copy of the household with its inputs keyed as core reads them.

    Each input's period gets core's own spelling, and a yearly value of a
    monthly variable becomes one value per month:

    - A flow's yearly value is a total. Explicit months keep their value and
      the rest is shared across the others, unrounded, even when negative.
    - A stock's yearly value, and any true/false, text or enum value, is
      copied to every month without its own.

    A variable with a rule of its own for yearly values keeps them for that
    rule. So does one that a yearly axis scans: the axis replaces the value,
    and core shares or copies each scanned one. Output requests stay as they
    were sent.
    """
    normalized = copy.deepcopy(household)
    scanned = _variables_scanned_by_year(normalized)
    for slot in walk_variable_slots(normalized, system):
        requested = [
            key for key, value in slot.period_map.items() if value is None
        ]
        inputs = _inputs_by_period(slot)
        if (
            slot.variable.definition_period == "month"
            and slot.variable_name not in scanned
            and (
                _is_shared_across_months(slot.variable)
                or _is_copied_to_months(slot.variable)
            )
        ):
            inputs = _spread_years(inputs, slot.variable)
        slot.period_map.clear()
        slot.period_map.update(inputs)
        for key in requested:
            slot.period_map.setdefault(key, None)
    return normalized


def _inputs_by_period(slot: VariableSlot) -> dict:
    """Return the inputs under core's name for each period.

    Of two values for one period, the later one is kept, and a key that names
    no period is left as it is.
    """
    return {
        str(period) if period is not None else key: value
        for key, period, value in slot.inputs()
    }


def _variables_scanned_by_year(household: dict) -> set[str]:
    axes = household.get("axes")
    names = set()
    for entry in axes if isinstance(axes, list) else ():
        for axis in entry if isinstance(entry, list) else (entry,):
            if not isinstance(axis, dict):
                continue
            period = read_period(axis.get("period"))
            if period is None or period.unit == "year":
                names.add(axis.get("name"))
    return names


def _spread_years(inputs: dict, variable) -> dict:
    """Replace each calendar year's value with twelve monthly values."""
    spread = dict(inputs)
    for key, value in inputs.items():
        period = read_period(key)
        if period is None or not _is_calendar_year(period):
            continue
        del spread[key]
        month_keys = _month_keys(period.start.year)
        unset = [
            month_key for month_key in month_keys if month_key not in inputs
        ]
        if not unset:
            continue
        if _is_shared_across_months(variable):
            explicit = [
                inputs[month_key]
                for month_key in month_keys
                if month_key in inputs
            ]
            value = _monthly_share(value, explicit, len(unset))
        spread.update(dict.fromkeys(unset, value))
    return spread


def _monthly_share(annual_value, explicit_months: list, unset_count: int):
    if not _all_finite([annual_value, *explicit_months]):
        return float(_as_number(annual_value)) / MONTHS_PER_YEAR
    remainder = _decimal(annual_value) - sum(map(_decimal, explicit_months))
    return float(remainder / unset_count)


def _all_finite(values: list) -> bool:
    return all(math.isfinite(_as_number(value)) for value in values)


def _decimal(value) -> Decimal:
    """Return the decimal number a value was written as."""
    number = _as_number(value)
    return Decimal(int(number) if isinstance(number, bool) else str(number))
