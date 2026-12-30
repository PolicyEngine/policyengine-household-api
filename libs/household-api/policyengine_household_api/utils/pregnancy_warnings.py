"""Warn when a pregnancy comes without the month that a state's rule reads.

In ten states, cash aid for a pregnancy alone depends on the month of the
pregnancy. From policyengine-us 2.299.4 the model follows those rules, so they
read more than ``is_pregnant``. The warning names the missing entry. It says
nothing about a result, and it never changes one.

This module imports no country package. The caller passes the running model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


# Before this version the model read ``is_pregnant`` alone in some of these
# states, so the warning would be false.
FIRST_MODEL_VERSION = (2, 299, 4)

_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_YEAR = re.compile(r"\d{4}")

_MONTH = "current_pregnancy_month"


@dataclass(frozen=True)
class PregnancyRule:
    """The entries that one state's rule for a pregnancy alone reads.

    They are those of the formulas of policyengine-us 2.299.4. ``first_year``
    and ``last_year`` are calendar years, and a rule without them holds for
    every year the model covers.
    """

    state: str
    # Any one of these gives the month of the pregnancy.
    entries: tuple[str, ...] = (_MONTH,)
    # What the rule reads besides.
    also_reads: tuple[str, ...] = ()
    note: str = ""
    first_year: int = 0
    last_year: int = 9999


PREGNANCY_RULES: dict[str, tuple[PregnancyRule, ...]] = {
    "DE": (PregnancyRule("Delaware"),),
    "FL": (
        PregnancyRule(
            "Florida",
            also_reads=("fl_tca_has_verified_pregnancy_work_restriction",),
        ),
    ),
    "HI": (PregnancyRule("Hawaii"),),
    # Idaho's rule changed on July 1, 2026.
    "ID": (
        PregnancyRule(
            "Idaho",
            entries=("id_tafi_months_until_due",),
            also_reads=("id_tafi_medically_unable_to_work",),
            first_year=2022,
            last_year=2025,
        ),
        PregnancyRule(
            "Idaho",
            also_reads=(
                "id_tafi_medically_unable_to_work",
                "id_tafi_months_until_due",
            ),
            note=(
                "Before July 2026 the last of these counts instead of the "
                "month."
            ),
            first_year=2026,
            last_year=2026,
        ),
        PregnancyRule(
            "Idaho",
            also_reads=("id_tafi_medically_unable_to_work",),
            first_year=2027,
        ),
    ),
    "LA": (PregnancyRule("Louisiana"),),
    "ME": (
        PregnancyRule(
            "Maine", entries=(_MONTH, "me_tanf_expected_delivery_date")
        ),
    ),
    "NE": (PregnancyRule("Nebraska", first_year=2016),),
    # From July 2024.
    "NM": (
        PregnancyRule(
            "New Mexico",
            also_reads=(
                "nm_works_pregnancy_medically_verified",
                "nm_works_unborn_child_eligible",
            ),
            first_year=2024,
        ),
    ),
    "UT": (PregnancyRule("Utah", entries=("ut_fep_verified_due_date",)),),
    "WI": (
        PregnancyRule(
            "Wisconsin", also_reads=("wi_works_verified_at_risk_pregnancy",)
        ),
    ),
}

_STATE_BY_FIPS = {
    10: "DE",
    12: "FL",
    15: "HI",
    16: "ID",
    22: "LA",
    23: "ME",
    31: "NE",
    35: "NM",
    49: "UT",
    55: "WI",
}

# How a request can give the state, in the order in which the model reads it.
_STATE_CODES = ("state_code", "state_code_str", "state_name")


@dataclass(frozen=True)
class PregnancyMonthWarning:
    """``is_pregnant`` came without the entry that the state's rule reads."""

    person: str
    years: tuple[str, ...]
    rule: PregnancyRule

    @property
    def message(self) -> str:
        rule = self.rule
        entries = " or ".join(f"`{name}`" for name in rule.entries)
        parts = [
            f"`is_pregnant` on `people/{self.person}` came without {entries} "
            f"for {_join(self.years)}.",
            f"In {rule.state}, cash aid for a pregnancy alone depends on the "
            "month of the pregnancy.",
            f"Send {entries} with a key for each month, such as "
            f"`{self.years[0]}-08`.",
        ]
        if rule.also_reads:
            names = _join(f"`{name}`" for name in rule.also_reads)
            parts.append(f"The rule also reads {names}.")
        if rule.note:
            parts.append(rule.note)
        return " ".join(parts)


def detect_pregnancy_warnings(
    household: dict, system, country_id: str, model_version: str | None
) -> list[PregnancyMonthWarning]:
    """Return a warning for each pregnant person whose state lacks an entry.

    One warning covers all years of a person with the same rule. There is
    none for a model before ``FIRST_MODEL_VERSION``, nor for one that lacks a
    name the warning would tell the caller to send.
    """
    if country_id != "us" or not _is_covered(model_version):
        return []

    people = household.get("people")
    if not isinstance(people, dict):
        return []

    axes = _axis_targets(household)
    warnings = []
    for index, (person, variables) in enumerate(people.items()):
        if not isinstance(variables, dict):
            continue
        years_by_rule: dict[PregnancyRule, list[str]] = {}
        for year in _years(variables, "is_pregnant", _is_yes):
            rule = _rule(_state(household, person, year), year, system)
            if rule is not None and not any(
                year in _years(variables, name)
                or (name, year, str(index)) in axes
                for name in rule.entries
            ):
                years_by_rule.setdefault(rule, []).append(year)
        warnings.extend(
            PregnancyMonthWarning(person=person, years=tuple(years), rule=rule)
            for rule, years in years_by_rule.items()
        )
    return warnings


def _is_covered(model_version: str | None) -> bool:
    """Whether the model is new enough, comparing the parts as numbers."""
    match = _VERSION.match(model_version or "")
    return (
        match is not None
        and tuple(int(part) for part in match.groups()) >= FIRST_MODEL_VERSION
    )


def _rule(state: str | None, year: str, system) -> PregnancyRule | None:
    for rule in PREGNANCY_RULES.get(state, ()):
        if rule.first_year <= int(year) <= rule.last_year:
            names = (*rule.entries, *rule.also_reads)
            if all(name in system.variables for name in names):
                return rule
    return None


def _years(variables: dict, name: str, counts=lambda value: value is not None):
    """Return the years for which the person has an entry that counts."""
    return sorted(
        {
            year
            for year, value in _values_by_year(variables.get(name))
            if counts(value)
        }
    )


def _state(household: dict, person: str, year: str) -> str | None:
    """Return the state code that the request gives for a person's home."""
    homes = household.get("households")
    for home in homes.values() if isinstance(homes, dict) else ():
        if not isinstance(home, dict):
            continue
        members = home.get("members")
        if not isinstance(members, list) or person not in members:
            continue
        for name in _STATE_CODES:
            for entry_year, value in _values_by_year(home.get(name)):
                if entry_year == year and isinstance(value, str) and value:
                    return value
        for entry_year, value in _values_by_year(home.get("state_fips")):
            if entry_year == year and value is not None:
                return _STATE_BY_FIPS.get(_as_int(value))
        return None
    return None


def _values_by_year(period_map) -> list[tuple[str, object]]:
    """Return each value with the year in which its period starts."""
    if not isinstance(period_map, dict):
        return []
    values = []
    for period_key, value in period_map.items():
        match = _YEAR.search(str(period_key))
        if match is not None:
            values.append((match.group(), value))
    return values


def _axis_targets(household: dict) -> list[tuple]:
    """Return the variable, year and place in its group that each axis sets."""
    axes = household.get("axes")
    return [
        (axis.get("name"), match.group(), str(axis.get("index") or 0))
        for entry in (axes if isinstance(axes, list) else ())
        for axis in (entry if isinstance(entry, list) else [entry])
        if isinstance(axis, dict)
        and (match := _YEAR.search(str(axis.get("period"))))
    ]


def _is_yes(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1")
    return isinstance(value, (bool, int, float)) and bool(value)


def _as_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _join(parts) -> str:
    """Write a list as "a", "a and b" or "a, b and c"."""
    *first, last = parts
    return f"{', '.join(first)} and {last}" if first else last
