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
import math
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
    # The successor stands on each person of the group. This picks the group's
    # answer from its people's: ``min`` needs a yes from all of them, ``max``
    # from one.
    from_members: Callable | None = None
    # What ``from_members`` means, for the warning.
    result_rule: str = ""
    # Only a "no" holds for every person of the group. A "yes" doesn't say
    # whom it means, unless the group has one person.
    only_no_is_shared: bool = False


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
        from_members=min,
        result_rule="true only if it is true for every person in the unit",
        hint="Use it on each person instead.",
    ),
    "has_co_denver_dhs_elderly_disabled": ReplacedVariable(
        place="spm_units",
        new_name="is_co_denver_dhs_elderly_disabled",
        from_members=max,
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
    """An old name was supplied and read, in whole or in part, as a new one."""

    variable: str
    entity_plural: str
    entity_id: str
    new_name: str
    message: str


@dataclass(frozen=True)
class OldNameSlot:
    """An old name to put back into the response, in its old place."""

    variable: str
    entity_plural: str
    entity_id: str
    new_name: str
    # Where the new name stands, as (entity plural, entity id) pairs.
    new_places: tuple[tuple[str, str], ...]
    from_members: Callable | None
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
                if hint is None:
                    entry = replaced_variable(
                        variable_name, entity_plural, system
                    )
                    if entry is None or not isinstance(
                        variables[variable_name], dict
                    ):
                        continue
                    if entry.new_name is not None:
                        warning, slot = _read_as_new_name(
                            entry,
                            variable_name,
                            entity_plural,
                            entity_id,
                            household,
                            cleaned_household,
                        )
                        warnings.append(warning)
                        if slot is not None:
                            old_names.append(slot)
                        continue
                    hint = entry.hint
                warnings.append(
                    DeprecatedVariableWarning(
                        variable=variable_name,
                        entity_plural=entity_plural,
                        entity_id=entity_id,
                        hint=hint,
                    )
                )
                del variables[variable_name]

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
        periods = {}
        for period, value in slot.periods.items():
            if value is None:
                results = [
                    _period_value(
                        result[plural][entity_id].get(slot.new_name), period
                    )
                    for plural, entity_id in slot.new_places
                ]
                value = (
                    results[0]
                    if slot.from_members is None
                    else _group_result(results, slot.from_members)
                )
            periods[period] = value
        result[slot.entity_plural][slot.entity_id][slot.variable] = periods
    return result


def _read_as_new_name(
    entry: ReplacedVariable,
    old_name: str,
    entity_plural: str,
    entity_id: str,
    household: dict,
    cleaned_household: dict,
) -> tuple[
    DeprecatedVariableWarning | ReplacedVariableWarning, OldNameSlot | None
]:
    """Move one old name to its new name and place in ``cleaned_household``.

    ``household`` is the request as it was sent. An entry under the new name
    there wins over the old name.
    """
    variables = cleaned_household[entity_plural][entity_id]
    periods = variables.pop(old_name)
    places = (
        _member_places(variables, cleaned_household)
        if entry.from_members
        else ((entity_plural, entity_id),)
    )
    if not places:
        return (
            DeprecatedVariableWarning(
                variable=old_name,
                entity_plural=entity_plural,
                entity_id=entity_id,
                hint=entry.hint,
            ),
            None,
        )

    taken = tuple(
        (plural, id_)
        for plural, id_ in places
        if entry.new_name in household[plural][id_]
    )
    free = tuple(place for place in places if place not in taken)

    kept = {}
    has_entry = False
    unclear = False
    for period, value in periods.items():
        if value is None:
            # Asking for a result never replaces what the new name holds.
            targets = places
        else:
            has_entry = True
            targets = free
            if (
                targets
                and entry.only_no_is_shared
                and len(places) > 1
                and not _says_no(value)
            ):
                unclear = True
                continue
        if not targets:
            continue
        for plural, id_ in targets:
            new_periods = cleaned_household[plural][id_].setdefault(
                entry.new_name, {}
            )
            if isinstance(new_periods, dict):
                new_periods.setdefault(period, value)
        kept[period] = value

    warning = ReplacedVariableWarning(
        variable=old_name,
        entity_plural=entity_plural,
        entity_id=entity_id,
        new_name=entry.new_name,
        message=_replaced_message(
            entry,
            old_name,
            _location(entity_plural, entity_id),
            entry_read=any(value is not None for value in kept.values()),
            entry_ignored=has_entry and not free,
            entry_unclear=unclear,
            result_asked=None in periods.values(),
            taken=taken,
        ),
    )
    if periods and not kept:
        return warning, None
    return warning, OldNameSlot(
        variable=old_name,
        entity_plural=entity_plural,
        entity_id=entity_id,
        new_name=entry.new_name,
        new_places=places,
        from_members=entry.from_members,
        periods=kept,
    )


def _replaced_message(
    entry: ReplacedVariable,
    old_name: str,
    location: str,
    *,
    entry_read: bool = False,
    entry_ignored: bool = False,
    entry_unclear: bool = False,
    result_asked: bool = False,
    taken: tuple[tuple[str, str], ...] = (),
) -> str:
    """Say what became of an old name, and what to send instead."""
    new_name = f"`{entry.new_name}`"
    if entry.from_members:
        new_name += " on each person in the unit"
    start = f"`{old_name}` on {location} is deprecated"
    parts = []

    if entry_ignored:
        parts.append(
            f"Input {start} and was ignored for this calculation, because "
            f"the request also holds {new_name}."
        )
    elif entry_unclear and not entry_read:
        parts.append(
            f"Input {start} and was ignored for this calculation, because a "
            "yes for the unit doesn't say which person it means."
        )
    elif entry_read or not result_asked:
        parts.append(f"Input {start} and was read as {new_name}.")
        if entry_unclear:
            parts.append(
                "Each yes was ignored, because it doesn't say which person "
                "it means."
            )
        if taken:
            kept = ", ".join(_location(*place) for place in taken)
            parts.append(f"What the request holds on {kept} was kept.")

    if result_asked:
        if not parts:
            parts.append(f"Output {start}.")
        if entry.from_members:
            parts.append(
                f"The result is given as {new_name}. On the unit it is "
                f"{entry.result_rule}."
            )
        else:
            parts.append(
                f"The result is that of {new_name}, given under both names."
            )

    parts.append(entry.hint)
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


def _group_result(results: list, pick: Callable):
    """Return a group's answer from its people's results.

    A result is a yes or no, or the number of months with a yes when a monthly
    variable is asked for by year. With axes it is a list with one number per
    step, and so is the group's.
    """
    if any(value is None for value in results):
        return None
    steps = [len(value) for value in results if isinstance(value, list)]
    if not steps:
        return pick(map(_as_answer, results), key=_strength)
    columns = [
        value if isinstance(value, list) else [_as_answer(value)] * steps[0]
        for value in results
    ]
    return [float(pick(row, key=_strength)) for row in zip(*columns)]


def _as_answer(value: Any):
    """Return a yes or no written as text as a boolean."""
    return not _says_no(value) if isinstance(value, str) else value


def _strength(answer) -> float:
    """Rank answers. An entered yes for a year holds for all its months."""
    return math.inf if answer is True else float(answer)


def _says_no(value: Any) -> bool:
    """Whether a yes-or-no value is a no, as a number or as text too."""
    if isinstance(value, str):
        return value.strip().lower() in ("false", "0")
    return value in (False, 0)


def _period_value(periods: Any, period: str):
    return periods.get(period) if isinstance(periods, dict) else None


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

    names = {
        axis.get("name")
        for entry in axes
        for axis in (entry if isinstance(entry, list) else [entry])
        if isinstance(axis, dict) and isinstance(axis.get("name"), str)
    }
    changed = False
    retained_entries = []

    for entry_index, entry in enumerate(axes):
        if isinstance(entry, list):
            retained_axes = []
            for axis_index, axis in enumerate(entry):
                location = f"{entry_index}][{axis_index}"
                if _drops_axis(axis, location, names, warnings, system):
                    changed = True
                    continue
                retained_axes.append(axis)
            if retained_axes:
                retained_entries.append(retained_axes)
            continue

        location = str(entry_index)
        if _drops_axis(entry, location, names, warnings, system):
            changed = True
            continue
        retained_entries.append(entry)

    if not changed:
        return
    if retained_entries:
        household["axes"] = retained_entries
    else:
        del household["axes"]


def _drops_axis(
    axis, location: str, names: set[str], warnings: list, system
) -> bool:
    """Whether to drop an axis. One under a renamed name is renamed in place.

    ``names`` are the variables of all axes as they were sent.
    """
    if not isinstance(axis, dict):
        return False

    variable_name = axis.get("name")
    hint = DEPRECATED_VARIABLES.get(variable_name)
    if hint is None:
        entry = replaced_name(variable_name, system)
        if entry is None:
            return False
        if entry.new_name is not None and not entry.from_members:
            is_taken = entry.new_name in names
            warnings.append(
                ReplacedVariableWarning(
                    variable=variable_name,
                    entity_plural="axes",
                    entity_id=location,
                    new_name=entry.new_name,
                    message=_replaced_message(
                        entry,
                        variable_name,
                        _location("axes", location),
                        entry_read=not is_taken,
                        entry_ignored=is_taken,
                    ),
                )
            )
            if not is_taken:
                axis["name"] = entry.new_name
            return is_taken
        hint = entry.hint

    warnings.append(
        DeprecatedVariableWarning(
            variable=variable_name,
            entity_plural="axes",
            entity_id=location,
            hint=hint,
        )
    )
    return True
