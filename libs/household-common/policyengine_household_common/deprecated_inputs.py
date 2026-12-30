"""Handle variable names that the running model no longer has.

Without this, a partner who passes a removed model variable (e.g.
``medical_out_of_pocket_expenses``, deleted in policyengine-us 1.673.0)
crashes the simulation with ``VariableNotFoundError`` (HTTP 500). Dropping
the input and surfacing a structured warning gives partners a soft
landing — every other output computes normally; only outputs that
depended on the deprecated input fall back to defaults.

A name with a clear successor is read as that successor instead of being
dropped, and ``restore_old_names`` puts its result back under the old name.
"""

import copy
from dataclasses import dataclass
from typing import Any, Callable


# Registry of removed/renamed model variables that legacy partner traffic
# may still pass. The value is a one-line migration hint surfaced verbatim
# in the warning message — keep it actionable.
DEPRECATED_VARIABLES: dict[str, str] = {
    "medical_out_of_pocket_expenses": (
        "Removed in policyengine-us 1.673.0. Migrate non-premium spending "
        "to `other_medical_expenses` and premium spending to "
        "`health_insurance_premiums`."
    ),
}


@dataclass(frozen=True)
class ReplacedVariable:
    """A name that a newer model version no longer has in its old place.

    Workers of more than one model version run the same code, so an entry
    applies only where the running model lacks the old name in ``place`` and
    has every name that the warning points to (see ``replaced_variable``).
    """

    # The entity group, by its plural, that used to hold the name.
    place: str
    # What to send instead, for a warning that the name was ignored.
    hint: str
    # Names the hint points to. The running model must have them.
    points_to: tuple[str, ...] = ()
    # The successor, if the old name is read as another one.
    new_name: str | None = None
    # The successor stands on each person of the group. This makes the group's
    # answer from its people's: ``all`` needs a yes from each, ``any`` from one.
    from_members: Callable | None = None
    # What ``from_members`` means, for the warning.
    result_rule: str = ""
    # Only a "no" holds for every person of the group. A "yes" doesn't say
    # whom it means, unless the group has one person.
    only_no_is_shared: bool = False

    @property
    def successor(self) -> str:
        """What to use now, as a warning writes it."""
        names = " and ".join(
            f"`{name}`" for name in self.points_to or (self.new_name,)
        )
        return (
            f"{names} on each person in the unit"
            if self.from_members
            else names
        )


REPLACED_VARIABLES: dict[str, ReplacedVariable] = {
    "la_school_readiness_credit_refundable": ReplacedVariable(
        place="tax_units",
        new_name="la_refundable_school_readiness_credit",
        hint="Use `la_refundable_school_readiness_credit` instead.",
    ),
    "la_school_readiness_credit_non_refundable": ReplacedVariable(
        place="tax_units",
        new_name="la_non_refundable_school_readiness_credit",
        hint=(
            "Use `la_non_refundable_school_readiness_credit` instead, which "
            "stops at the tax owed."
        ),
    ),
    "la_school_readiness_credit": ReplacedVariable(
        place="tax_units",
        points_to=(
            "la_refundable_school_readiness_credit",
            "la_non_refundable_school_readiness_credit",
        ),
        hint=(
            "Use `la_refundable_school_readiness_credit` and "
            "`la_non_refundable_school_readiness_credit`, which add up to "
            "the credit."
        ),
    ),
    "la_school_readiness_credit_refundable_eligible": ReplacedVariable(
        place="tax_units",
        points_to=("la_refundable_school_readiness_credit",),
        hint=(
            "Nothing replaces it. The model calculates "
            "`la_refundable_school_readiness_credit` without it."
        ),
    ),
    "ca_ala_general_assistance_personal_property_eligible": ReplacedVariable(
        place="spm_units",
        new_name="ca_ala_general_assistance_personal_property_eligible",
        from_members=all,
        result_rule="true only if it is true for every person in the unit",
        hint="Use it on each person instead.",
    ),
    "has_co_denver_dhs_elderly_disabled": ReplacedVariable(
        place="spm_units",
        new_name="is_co_denver_dhs_elderly_disabled",
        from_members=any,
        result_rule="true if it is true for at least one person in the unit",
        only_no_is_shared=True,
        hint="Use `is_co_denver_dhs_elderly_disabled` on each person instead.",
    ),
    # The two cost groups below had other codes than `medicaid_cost_group`,
    # which also sets the price of federal Medicaid. Reading one as the other
    # would change results the caller didn't ask to change.
    "or_healthier_oregon_group": ReplacedVariable(
        place="people",
        points_to=("medicaid_cost_group",),
        hint=(
            "The model now uses `medicaid_cost_group`, which has other "
            "values and applies to Medicaid as well."
        ),
    ),
    "wa_apple_health_group": ReplacedVariable(
        place="people",
        points_to=("medicaid_cost_group", "medicaid_non_ltss_cost_group"),
        hint=(
            "The model now uses `medicaid_cost_group` for children and "
            "`medicaid_non_ltss_cost_group` for Apple Health Expansion. Both "
            "have other values, and the first applies to Medicaid as well."
        ),
    ),
    "msp_payment_was_allocated": ReplacedVariable(
        place="people",
        points_to=("msp",),
        hint=(
            "It was an internal mark of the model, and nothing replaces it. "
            "Send `msp` for each month instead."
        ),
    ),
}


@dataclass(frozen=True)
class DeprecatedVariableWarning:
    """A removed/renamed variable was supplied; dropped before the engine ran."""

    variable: str
    entity_plural: str
    entity_id: str
    hint: str

    @property
    def message(self) -> str:
        return (
            f"Input `{self.variable}` on "
            f"{_location(self.entity_plural, self.entity_id)} is deprecated "
            f"and was ignored for this calculation. {self.hint}"
        )


@dataclass(frozen=True)
class ReplacedVariableWarning:
    """An old name was supplied that ``REPLACED_VARIABLES`` lists."""

    variable: str
    entity_plural: str
    entity_id: str
    message: str


@dataclass(frozen=True)
class OldNameSlot:
    """An old name to put back into the response, in its old place."""

    entry: ReplacedVariable
    variable: str
    entity_plural: str
    entity_id: str
    # Where the new name stands, as (entity plural, entity id) pairs.
    new_places: tuple[tuple[str, str], ...]
    # The entries that were read, and None for each result asked for.
    periods: dict


@dataclass(frozen=True)
class DeprecatedInputsResult:
    """A household copy without deprecated names, plus warnings.

    ``old_names`` lists what ``restore_old_names`` puts back after the
    calculation.
    """

    household: dict
    warnings: list[DeprecatedVariableWarning | ReplacedVariableWarning]
    old_names: tuple[OldNameSlot, ...] = ()


def replaced_variable(
    name: str, entity_plural: str, system
) -> ReplacedVariable | None:
    """Return the entry for ``name`` in this place, if it applies.

    It applies while the running model lacks the old name in its old place
    and has the names the warning points to. So nothing changes for a model
    version that still has the old name, nor for another country's model.
    """
    entry = REPLACED_VARIABLES.get(name)
    if entry is None or system is None or entity_plural != entry.place:
        return None
    if _model_place(name, system) == entry.place:
        return None
    if entry.new_name is not None:
        new_place = "people" if entry.from_members else entry.place
        if _model_place(entry.new_name, system) != new_place:
            return None
    if any(other not in system.variables for other in entry.points_to):
        return None
    return entry


def replaced_name(name: str, system) -> ReplacedVariable | None:
    """Return the entry for a name the running model lacks in every place.

    Axes and usage counts name a variable without its place.
    """
    entry = REPLACED_VARIABLES.get(name)
    if entry is None or system is None or name in system.variables:
        return None
    return replaced_variable(name, entry.place, system)


def drop_deprecated_inputs(
    household: dict, system=None
) -> DeprecatedInputsResult:
    """Return a household copy without names the running model lacks.

    A name in ``DEPRECATED_VARIABLES`` is dropped. One in
    ``REPLACED_VARIABLES`` is read as its successor or dropped, if ``system``,
    the running model, no longer has it. Without ``system`` that second list
    isn't used.

    Returns one warning per (entity, deprecated-key) occurrence. The
    caller's ``household`` is never mutated; downstream validation and
    simulation receive the returned copy.

    Non-dict inputs are returned unchanged with no warnings; the
    Pydantic schema check that runs immediately after will reject the
    bad shape with a 400.
    """
    warnings: list[DeprecatedVariableWarning | ReplacedVariableWarning] = []
    old_names: list[OldNameSlot] = []

    if not isinstance(household, dict):
        return DeprecatedInputsResult(household=household, warnings=warnings)

    cleaned_household = copy.deepcopy(household)

    for entity_plural, entity_group in cleaned_household.items():
        if entity_plural == "axes":
            continue
        if not isinstance(entity_group, dict):
            continue
        for entity_id, variables in entity_group.items():
            if not isinstance(variables, dict):
                continue
            for variable_name in list(variables.keys()):
                hint = DEPRECATED_VARIABLES.get(variable_name)
                if hint is not None:
                    warnings.append(
                        DeprecatedVariableWarning(
                            variable=variable_name,
                            entity_plural=entity_plural,
                            entity_id=entity_id,
                            hint=hint,
                        )
                    )
                    del variables[variable_name]
                    continue
                entry = replaced_variable(variable_name, entity_plural, system)
                if entry is None or not isinstance(
                    variables[variable_name], dict
                ):
                    continue
                message, slot = _replace(
                    entry,
                    variable_name,
                    (entity_plural, entity_id),
                    household,
                    cleaned_household,
                )
                warnings.append(
                    ReplacedVariableWarning(
                        variable=variable_name,
                        entity_plural=entity_plural,
                        entity_id=entity_id,
                        message=message,
                    )
                )
                if slot is not None:
                    old_names.append(slot)

    _replace_deprecated_axes(cleaned_household, warnings, system)

    return DeprecatedInputsResult(
        household=cleaned_household,
        warnings=warnings,
        old_names=tuple(old_names),
    )


def restore_old_names(
    result: dict, old_names: tuple[OldNameSlot, ...]
) -> dict:
    """Add each old name that was read to a calculated household.

    The old place holds the entries as they were sent and, for each result
    asked for, the result of the new name. A group whose successor stands on
    each person gets one answer from its people's.
    """
    for slot in old_names:
        result[slot.entity_plural][slot.entity_id][slot.variable] = {
            period: _result(result, slot, period) if value is None else value
            for period, value in slot.periods.items()
        }
    return result


def _replace(
    entry: ReplacedVariable,
    old_name: str,
    place: tuple[str, str],
    household: dict,
    cleaned_household: dict,
) -> tuple[str, OldNameSlot | None]:
    """Take one old name out of ``cleaned_household``, and return its warning.

    Each period goes to the new name, if there is one. ``household`` is the
    request as it was sent: where that has an entry of its own under the new
    name for the same period, its own entry stays.
    """
    entity_plural, entity_id = place
    variables = cleaned_household[entity_plural][entity_id]
    periods = variables.pop(old_name)
    if entry.from_members:
        new_places = _member_places(variables, cleaned_household)
    else:
        new_places = (place,) if entry.new_name else ()
    if not new_places:
        return _ignored_message(entry, old_name, place, periods), None

    read = {}
    is_taken = is_unclear = False
    for period, value in periods.items():
        if (
            entry.only_no_is_shared
            and len(new_places) > 1
            and not (value is None or _says_no(value))
        ):
            is_unclear = True
            continue
        for plural, id_ in new_places:
            sent = household[plural][id_].get(entry.new_name, {})
            if not isinstance(sent, dict) or (
                value is not None and _has_entry(sent, period)
            ):
                is_taken = True
                continue
            new_periods = cleaned_household[plural][id_].setdefault(
                entry.new_name, {}
            )
            if new_periods.get(period) is None:
                new_periods[period] = value
            read[period] = value

    is_entered = any(value is not None for value in read.values())
    message = _replaced_message(
        entry,
        old_name,
        place,
        is_read=is_entered or is_taken or not periods,
        is_taken=is_taken,
        is_unclear=is_unclear,
        is_asked=None in read.values(),
    )
    if periods and not read:
        return message, None
    return message, OldNameSlot(
        entry=entry,
        variable=old_name,
        entity_plural=entity_plural,
        entity_id=entity_id,
        new_places=new_places,
        periods=read,
    )


def _has_entry(periods: dict, period: str) -> bool:
    """Whether a value is entered for the period, or for the year it is in."""
    return any(periods.get(key) is not None for key in (period, period[:4]))


def _replaced_message(
    entry: ReplacedVariable,
    old_name: str,
    place: tuple[str, str],
    *,
    is_read: bool = False,
    is_taken: bool = False,
    is_unclear: bool = False,
    is_asked: bool = False,
) -> str:
    """Say what became of an old name, and what to send instead."""
    start = f"`{old_name}` on {_location(*place)} is deprecated"
    parts = []
    if is_read:
        parts.append(
            f"Input {start} and was read as {entry.successor}"
            + (
                ", except where the request already has an entry there for "
                "the same period."
                if is_taken
                else "."
            )
        )
        if is_unclear:
            parts.append(
                "Each yes was ignored, because it doesn't say which person "
                "it means."
            )
    elif is_unclear:
        parts.append(
            f"Input {start} and was ignored for this calculation, because a "
            "yes for the unit doesn't say which person it means."
        )
    if is_asked:
        if not parts:
            parts.append(f"Output {start}.")
        parts.append(
            f"The result is given as {entry.successor}. On the unit it is "
            f"{entry.result_rule}."
            if entry.from_members
            else f"The result is that of {entry.successor}, given under both "
            "names."
        )
    return " ".join([*parts, entry.hint])


def _ignored_message(
    entry: ReplacedVariable,
    old_name: str,
    place: tuple[str, str],
    periods: dict,
) -> str:
    """Say that an old name was left out, as an entry, as a result or both."""
    start = f"`{old_name}` on {_location(*place)} is deprecated"
    is_asked = None in periods.values()
    parts = []
    if not is_asked or any(value is not None for value in periods.values()):
        parts.append(
            f"Input {start} and was ignored for this calculation. {entry.hint}"
        )
    if is_asked:
        parts.append(
            f"Output {start}, and its result isn't available. Ask for "
            f"{entry.successor} instead."
        )
    return " ".join(parts)


def _member_places(
    group: dict, household: dict
) -> tuple[tuple[str, str], ...]:
    """Return the place of each person the group lists."""
    members = group.get("members")
    people = household.get("people")
    if not isinstance(members, list) or not isinstance(people, dict):
        return ()
    return tuple(
        ("people", person)
        for person in dict.fromkeys(members)
        if isinstance(people.get(person), dict)
    )


def _result(result: dict, slot: OldNameSlot, period: str):
    """Return the new name's result for an old name's place and period."""
    found = [
        result[plural][id_][slot.entry.new_name]
        for plural, id_ in slot.new_places
    ]
    combine = slot.entry.from_members
    if combine is None:
        return found[0][period]
    # The model answers a yes or no for a year with that of its last month, so
    # a person's entry for that month goes before one for the year.
    answers = [
        periods.get(f"{period}-12", periods.get(period)) for periods in found
    ]
    return _by_step(
        lambda row: combine(not _says_no(answer) for answer in row), answers
    )


def _by_step(function: Callable, values):
    """Apply ``function`` to values, with axes to each step by itself.

    A result along axes is a list with one number per step, and any other
    value holds for all steps. There is no answer if one of the values is None.
    """
    if any(value is None for value in values):
        return None
    steps = [len(value) for value in values if isinstance(value, list)]
    if not steps:
        return function(values)
    rows = zip(
        *(
            value if isinstance(value, list) else [value] * steps[0]
            for value in values
        )
    )
    return [_by_step(lambda row: float(function(row)), row) for row in rows]


def _says_no(value: Any) -> bool:
    """Whether a yes-or-no value is a no, as a number or as text too."""
    if isinstance(value, str):
        return value.strip().lower() in ("false", "0")
    return value in (False, 0)


def _model_place(name: str, system) -> str | None:
    """Return the plural of the entity that holds ``name`` in the model."""
    variable = system.variables.get(name)
    return getattr(getattr(variable, "entity", None), "plural", None)


def _location(entity_plural: str, entity_id: str) -> str:
    if entity_plural == "axes":
        return f"`axes[{entity_id}].name`"
    return f"`{entity_plural}/{entity_id}`"


def _replace_deprecated_axes(household: dict, warnings: list, system) -> None:
    axes = household.get("axes")
    if not isinstance(axes, list):
        return

    targets = [
        _axis_target(axis)
        for entry in axes
        for axis in (entry if isinstance(entry, list) else [entry])
        if isinstance(axis, dict)
    ]
    # The names that an entity of the request holds in their old place.
    found = {warning.variable for warning in warnings}
    changed = False
    retained_entries = []

    for entry_index, entry in enumerate(axes):
        if isinstance(entry, list):
            retained_axes = []
            for axis_index, axis in enumerate(entry):
                location = f"{entry_index}][{axis_index}"
                if _drops_axis(
                    axis, location, targets, found, warnings, system
                ):
                    changed = True
                    continue
                retained_axes.append(axis)
            if retained_axes:
                retained_entries.append(retained_axes)
            continue

        location = str(entry_index)
        if _drops_axis(entry, location, targets, found, warnings, system):
            changed = True
            continue
        retained_entries.append(entry)

    if not changed:
        return
    if retained_entries:
        household["axes"] = retained_entries
    else:
        del household["axes"]


def _axis_target(axis: dict) -> tuple:
    """Return what an axis varies. Two axes can't vary the same thing."""
    return (
        axis.get("name"),
        str(axis.get("period")),
        str(axis.get("index") or 0),
    )


def _drops_axis(
    axis,
    location: str,
    targets: list[tuple],
    found: set[str],
    warnings: list,
    system,
) -> bool:
    """Whether to drop an axis. One under a renamed name is renamed in place.

    ``targets`` are those of all axes as they were sent.
    """
    if not isinstance(axis, dict):
        return False

    variable_name = axis.get("name")
    place = ("axes", location)
    hint = DEPRECATED_VARIABLES.get(variable_name)
    entry = replaced_name(variable_name, system)
    if entry is not None and entry.new_name and not entry.from_members:
        renamed = {**axis, "name": entry.new_name}
        is_taken = _axis_target(renamed) in targets
        message = (
            f"Input `{variable_name}` on {_location(*place)} is deprecated "
            "and was ignored for this calculation, because another axis "
            f"varies {entry.successor} for the same period and `index`. "
            f"{entry.hint}"
            if is_taken
            else _replaced_message(entry, variable_name, place, is_read=True)
        )
        warnings.append(
            ReplacedVariableWarning(variable_name, *place, message)
        )
        axis["name"] = entry.new_name
        return is_taken
    if entry is not None:
        hint = entry.hint
    if hint is not None:
        warnings.append(DeprecatedVariableWarning(variable_name, *place, hint))
        return True
    if variable_name in found:
        message = (
            f"Input `{variable_name}` on {_location(*place)} now varies one "
            "person, the one at its `index`, and not the whole unit. To vary "
            "several people together, add an axis for each to the same list."
        )
        warnings.append(
            ReplacedVariableWarning(variable_name, *place, message)
        )
    return False
