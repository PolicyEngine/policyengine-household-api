"""Check a household's scan axes, and write them as policyengine-core reads them.

Each entry of ``axes`` is one dimension of the scan: one axis, or a list of
axes that vary together. Dimensions are crossed.
"""

import math
from dataclasses import dataclass

from policyengine_household_api.utils.number_inputs import parse_number_text
from policyengine_household_api.utils.period_inputs import (
    FutureRefusalWarning,
    is_calendar_period,
    read_period,
)

# Axes multiply the computation cost by count_0 * count_1 * ... for each
# entry, so uncapped axes can be used to DoS the compute pool. Keep these
# conservative.
MAX_AXES_ENTRIES = 10
MAX_AXES_COUNT = 100
MAX_SCAN_POINTS = 10_000


@dataclass(frozen=True)
class _Axis:
    """One axis, its place in the request and the dimension it is part of."""

    location: str
    dimension: int
    fields: dict
    # The axis whose count the whole dimension uses, None for that axis.
    first: "_Axis | None" = None


def is_scan(household: dict) -> bool:
    """Whether the household has axes. ``null`` axes are none."""
    return household.get("axes") is not None


def validate_axes(household: dict) -> None:
    """Raise ``ValueError`` for malformed or too many axes."""
    axes = household.get("axes")
    if axes is None:
        return
    if not isinstance(axes, list):
        raise ValueError("'axes' must be a list")
    if len(axes) > MAX_AXES_ENTRIES:
        raise ValueError(
            f"'axes' may contain at most {MAX_AXES_ENTRIES} entries; "
            f"got {len(axes)}"
        )
    for axis in _walk_axes(axes):
        name = axis.fields.get("name")
        if not isinstance(name, str) or name == "":
            raise ValueError(
                f"'{axis.location}.name' must be a non-empty string"
            )
        if axis.fields.get("count") is not None:
            _check_count_size(axis, _read_axis_number(axis, "count"))


def validate_scan(household: dict, system) -> None:
    """Raise ``ValueError`` for an axis this household cannot be scanned along.

    Runs once the axes of deprecated variables, which need no more than a
    name, are dropped.
    """
    if not is_scan(household):
        return
    targets = set()
    for axis in _walk_axes(household["axes"]):
        _read_bound(axis, "min")
        # A scan of one point is at min, so max isn't read.
        if _read_count(axis.first or axis) > 1:
            _read_bound(axis, "max")
        name = axis.fields["name"]
        variable = system.variables[name]
        entities = household.get(variable.entity.plural)
        entity_count = len(entities) if isinstance(entities, dict) else 0
        index = _read_index(axis)
        # A group the request leaves out is one the model fills in.
        if not 0 <= index < max(entity_count, 1):
            raise ValueError(
                f"'{axis.location}.index' must pick one of the "
                f"{entity_count} `{variable.entity.plural}`, counted from 0"
            )
        period = _read_axis_period(axis)
        target = (name, None if period is None else str(period), index)
        if target in targets:
            raise ValueError(
                f"'{axis.location}' scans the same variable, period and "
                "index as an earlier axis"
            )
        targets.add(target)


def detect_axis_refusals(
    household: dict, system
) -> list[FutureRefusalWarning]:
    """Return a warning for each scan a later release will refuse."""
    if not is_scan(household):
        return []
    warnings = []
    points = 1
    for axis in _walk_axes(household["axes"]):
        if axis.first is None:
            points *= _read_count(axis)
        for field_name, problem in _axis_problems(axis, system):
            warnings.append(
                FutureRefusalWarning(
                    f"'{axis.location}.{field_name}'", problem
                )
            )
    if points > MAX_SCAN_POINTS:
        warnings.append(
            FutureRefusalWarning(
                "'axes'",
                f"makes {points} points. The most is {MAX_SCAN_POINTS}.",
            )
        )
    return warnings


def _axis_problems(axis: _Axis, system):
    """Yield what is wrong with an axis, beside the first of its dimension."""
    first = axis.first or axis
    for field_name in ("count", "index", "min", "max"):
        if isinstance(axis.fields.get(field_name), bool):
            yield field_name, "must be a number, but it is true or false."
    if _read_number(axis, "max") is None:
        yield "max", "must be a finite number."
    if _read_number(axis, "count") != _read_count(first):
        yield (
            "count",
            f"must equal '{first.location}.count', because the two vary "
            "together.",
        )
    variable = system.variables[axis.fields["name"]]
    first_entity = system.variables[first.fields["name"]].entity.plural
    if variable.entity.plural != first_entity:
        yield (
            "name",
            f"must be a variable of `{first_entity}`, like "
            f"'{first.location}.name', because the two vary together.",
        )
    period = _read_axis_period(axis)
    if period is not None and not (
        is_calendar_period(period)
        and (
            period.unit == "year"
            or variable.definition_period in ("month", "day")
        )
    ):
        yield (
            "period",
            f"must be a calendar {variable.definition_period}, or its values "
            "aren't the ones calculated with.",
        )


def normalize_axes(axes: list) -> list[list[dict]]:
    """Return the axes as core takes them: a list of dimensions."""
    dimensions: dict[int, list[dict]] = {}
    for axis in _walk_axes(axes):
        fields = {
            **axis.fields,
            "count": _read_count(axis.first or axis),
            "index": _read_index(axis),
        }
        if fields["count"] == 1:
            fields["max"] = fields["min"]
        period = _read_axis_period(axis)
        if period is None:
            fields.pop("period", None)
        else:
            fields["period"] = str(period)
        dimensions.setdefault(axis.dimension, []).append(fields)
    return list(dimensions.values())


def _walk_axes(axes: list) -> list[_Axis]:
    walked = []
    for dimension, entry in enumerate(axes):
        if entry == []:
            raise ValueError(f"'axes[{dimension}]' must have an axis")
        location = f"axes[{dimension}]"
        first = None
        for position, fields in enumerate(
            entry if isinstance(entry, list) else [entry]
        ):
            if not isinstance(fields, dict):
                raise ValueError(
                    f"'{location}' must be an object or list of objects"
                )
            axis = _Axis(
                location=f"{location}[{position}]"
                if isinstance(entry, list)
                else location,
                dimension=dimension,
                fields=fields,
                first=first,
            )
            first = first or axis
            walked.append(axis)
    return walked


def _read_number(axis: _Axis, field_name: str):
    value = axis.fields.get(field_name)
    if isinstance(value, str):
        value = parse_number_text(value)
    if isinstance(value, (int, float)) and math.isfinite(value):
        return value
    return None


def _read_axis_number(axis: _Axis, field_name: str):
    number = _read_number(axis, field_name)
    if number is None:
        raise ValueError(f"'{axis.location}.{field_name}' must be an integer")
    return number


def _read_whole_number(axis: _Axis, field_name: str) -> int:
    number = _read_axis_number(axis, field_name)
    if number != int(number):
        raise ValueError(f"'{axis.location}.{field_name}' must be an integer")
    return int(number)


def _check_count_size(axis: _Axis, count) -> None:
    if not 1 <= int(count) <= MAX_AXES_COUNT:
        raise ValueError(
            f"'{axis.location}.count' must be between 1 and "
            f"{MAX_AXES_COUNT}; got {count}"
        )


def _read_count(axis: _Axis) -> int:
    count = _read_whole_number(axis, "count")
    _check_count_size(axis, count)
    return count


def _read_index(axis: _Axis) -> int:
    if axis.fields.get("index") is None:
        return 0
    return _read_whole_number(axis, "index")


def _read_bound(axis: _Axis, field_name: str) -> None:
    if _read_number(axis, field_name) is None:
        raise ValueError(
            f"'{axis.location}.{field_name}' must be a finite number"
        )


def _read_axis_period(axis: _Axis):
    """Return the axis's period, or None to scan the model's default one."""
    given = axis.fields.get("period")
    if given is None:
        return None
    period = read_period(given)
    if period is None or period.unit not in ("year", "month"):
        raise ValueError(
            f"'{axis.location}.period' must be a year or a month, such as "
            '"2026" or "2026-01"'
        )
    return period
