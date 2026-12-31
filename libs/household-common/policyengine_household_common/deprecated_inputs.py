"""Detect and drop deprecated input variables before they reach the engine.

Without this, a partner who passes a removed model variable (e.g.
``medical_out_of_pocket_expenses``, deleted in policyengine-us 1.673.0)
crashes the simulation with ``VariableNotFoundError`` (HTTP 500). Dropping
the input and surfacing a structured warning gives partners a soft
landing — every other output computes normally; only outputs that
depended on the deprecated input fall back to defaults.
"""

import copy
from dataclasses import dataclass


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

# Names that policyengine-us 2.239.23 has and 2.299.4 replaced. Workers of both
# versions run this code, so a hint applies only where the running model no
# longer has the name, or has it on another entity (see ``_hint``).
REPLACED_VARIABLES: dict[str, str] = {
    "la_school_readiness_credit": (
        "Use `la_refundable_school_readiness_credit` and "
        "`la_non_refundable_school_readiness_credit` on the tax unit, which "
        "add up to the credit."
    ),
    "la_school_readiness_credit_refundable": (
        "Use `la_refundable_school_readiness_credit` on the tax unit."
    ),
    "la_school_readiness_credit_non_refundable": (
        "Use `la_non_refundable_school_readiness_credit` on the tax unit."
    ),
    "la_school_readiness_credit_refundable_eligible": (
        "Nothing replaces it. Use `la_refundable_school_readiness_credit` on "
        "the tax unit for the credit itself."
    ),
    "ca_ala_general_assistance_personal_property_eligible": (
        "Use it on each person instead of the SPM unit."
    ),
    "has_co_denver_dhs_elderly_disabled": (
        "Use `is_co_denver_dhs_elderly_disabled` on each person."
    ),
    "or_healthier_oregon_group": (
        "Use `medicaid_cost_group` on each person, which has other values and "
        "applies to Medicaid as well."
    ),
    "wa_apple_health_group": (
        "Use `medicaid_cost_group` for children and "
        "`medicaid_non_ltss_cost_group` for Apple Health Expansion, both on "
        "each person and with other values."
    ),
    "msp_payment_was_allocated": (
        "Nothing replaces it. Use `msp` on each person for each month."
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
        location = f"`{self.entity_plural}/{self.entity_id}`"
        if self.entity_plural == "axes":
            location = f"`axes[{self.entity_id}].name`"
        return (
            f"Input `{self.variable}` on {location} is deprecated and was "
            f"ignored for this calculation. {self.hint}"
        )


@dataclass(frozen=True)
class DeprecatedInputsResult:
    """A household copy with deprecated inputs removed plus warnings."""

    household: dict
    warnings: list[DeprecatedVariableWarning]


def drop_deprecated_inputs(
    household: dict,
    system=None,
) -> DeprecatedInputsResult:
    """Return a household copy with deprecated input keys stripped.

    ``system`` is the running model. Without it, ``REPLACED_VARIABLES`` isn't
    used.

    Returns one warning per (entity, deprecated-key) occurrence. The
    caller's ``household`` is never mutated; downstream validation and
    simulation receive the returned copy.

    Non-dict inputs are returned unchanged with no warnings; the
    Pydantic schema check that runs immediately after will reject the
    bad shape with a 400.
    """
    warnings: list[DeprecatedVariableWarning] = []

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
                hint = _hint(variable_name, entity_plural, system)
                if hint is None:
                    continue
                warnings.append(
                    DeprecatedVariableWarning(
                        variable=variable_name,
                        entity_plural=entity_plural,
                        entity_id=entity_id,
                        hint=hint,
                    )
                )
                del variables[variable_name]

    _drop_deprecated_axes(cleaned_household, warnings, system)

    return DeprecatedInputsResult(
        household=cleaned_household, warnings=warnings
    )


def is_ignored_name(variable_name: str, system) -> bool:
    """Return whether a name that ``system`` lacks is dropped with a warning.

    Only the US model ever had the replaced names. Anywhere else they stay an
    error, like any other unknown name.
    """
    return variable_name in DEPRECATED_VARIABLES or (
        variable_name in REPLACED_VARIABLES
        and "state_fips" in getattr(system, "variables", {})
    )


def is_ignored_input(variable_name: str, entity_plural: str, system) -> bool:
    """Return whether ``drop_deprecated_inputs`` drops a name in this place."""
    return _hint(variable_name, entity_plural, system) is not None


def _hint(variable_name: str, entity_plural: str, system) -> str | None:
    """Return the hint for a name to drop, or None for a name to keep."""
    hint = REPLACED_VARIABLES.get(variable_name)
    if hint is None or not is_ignored_name(variable_name, system):
        return DEPRECATED_VARIABLES.get(variable_name)
    variable = system.variables.get(variable_name)
    # The Alameda name still exists, but on each person and not on the unit.
    is_moved = (
        variable_name == "ca_ala_general_assistance_personal_property_eligible"
        and entity_plural == "spm_units"
        and variable is not None
        and variable.entity.plural == "people"
    )
    return hint if variable is None or is_moved else None


def _drop_deprecated_axes(
    household: dict, warnings: list[DeprecatedVariableWarning], system
) -> None:
    axes = household.get("axes")
    if not isinstance(axes, list):
        return

    changed = False
    retained_entries = []

    for entry_index, entry in enumerate(axes):
        if isinstance(entry, list):
            retained_axes = []
            for axis_index, axis in enumerate(entry):
                location = f"{entry_index}][{axis_index}"
                if _is_deprecated_axis(axis, location, warnings, system):
                    changed = True
                    continue
                retained_axes.append(axis)
            if retained_axes:
                retained_entries.append(retained_axes)
            continue

        location = str(entry_index)
        if _is_deprecated_axis(entry, location, warnings, system):
            changed = True
            continue
        retained_entries.append(entry)

    if not changed:
        return
    if retained_entries:
        household["axes"] = retained_entries
    else:
        del household["axes"]


def _is_deprecated_axis(
    axis, location: str, warnings: list[DeprecatedVariableWarning], system
) -> bool:
    if not isinstance(axis, dict):
        return False

    variable_name = axis.get("name")
    hint = _hint(variable_name, "axes", system)
    if hint is None:
        return False

    warnings.append(
        DeprecatedVariableWarning(
            variable=variable_name,
            entity_plural="axes",
            entity_id=location,
            hint=hint,
        )
    )
    return True
