"""Warn when a pregnancy comes without the month that a state's rule reads.

Ten states pay cash aid for a pregnancy alone only near the birth. From
policyengine-us 2.299.4 the model follows those rules, so ``is_pregnant``
without the month of the pregnancy, or without the due date in Utah, gives
no such aid. The warning says so. It never changes a result.

This module imports no country package. The caller passes the running model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


# Before this version the model paid the aid for ``is_pregnant`` alone in some
# of these states, so the warning would be false.
FIRST_MODEL_VERSION = (2, 299, 4)

_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_YEAR = re.compile(r"\d{4}")

_MONTH = "current_pregnancy_month"


@dataclass(frozen=True)
class PregnancyRule:
    """What the model reads in one state before it pays for a pregnancy alone.

    The months are those of the parameters and formulas of policyengine-us
    2.299.4. ``first_year`` and ``last_year`` are full calendar years, and a
    rule without them holds for every year the model covers.
    """

    state: str
    # The end of "{state} pays cash aid for a pregnancy alone ...".
    pays: str
    # An entry with an example, given as month of the year and value.
    example: tuple[str, str]
    # Any one of these is enough for the rule. The first one is the example's.
    entries: tuple[str, ...] = (_MONTH,)
    # Entries that the rule needs besides.
    needs: tuple[str, ...] = ()
    # Entries that only the last sentence names.
    mentions: tuple[str, ...] = ()
    includes_none: str = "so this calculation includes none"
    last_sentence: str = ""
    first_year: int = 0
    last_year: int = 9999


# The parameters named below are under gov/states in policyengine-us.
PREGNANCY_RULES: dict[str, tuple[PregnancyRule, ...]] = {
    # de/dhss/tanf/eligibility/pregnancy_month
    "DE": (PregnancyRule("Delaware", "from month 9", ("05", "9")),),
    # fl/dcf/tanf/eligibility/pregnancy_month and
    # pregnancy_month_with_work_restriction
    "FL": (
        PregnancyRule(
            "Florida",
            "from month 9, or from month 7 if a doctor has ordered the "
            "person not to work",
            ("05", "9"),
            mentions=("fl_tca_has_verified_pregnancy_work_restriction",),
            last_sentence=(
                "Add `fl_tca_has_verified_pregnancy_work_restriction` if "
                "there is such an order."
            ),
        ),
    ),
    # hi/dhs/tanf/eligibility/pregnancy_month
    "HI": (PregnancyRule("Hawaii", "from month 9", ("05", "9")),),
    # id/tafi/eligibility/pregnancy_months_before_due until June 2026, then
    # third_trimester_start_month
    "ID": (
        PregnancyRule(
            "Idaho",
            "from three months before the month of the birth, if the person "
            "is medically unable to work",
            ("05", "3"),
            entries=("id_tafi_months_until_due",),
            needs=("id_tafi_medically_unable_to_work",),
            first_year=2022,
            last_year=2025,
        ),
        PregnancyRule(
            "Idaho",
            "from month 7, if the person is medically unable to work",
            ("07", "7"),
            needs=("id_tafi_medically_unable_to_work",),
            mentions=("id_tafi_months_until_due",),
            includes_none=(
                "so this calculation includes none from July 2026 on"
            ),
            last_sentence=(
                "For the months before July 2026 send "
                "`id_tafi_months_until_due` instead of the month."
            ),
            first_year=2026,
            last_year=2026,
        ),
        PregnancyRule(
            "Idaho",
            "from month 7, if the person is medically unable to work",
            ("05", "7"),
            needs=("id_tafi_medically_unable_to_work",),
            first_year=2027,
        ),
    ),
    # la/dcfs/fitap/eligibility/minimum_pregnancy_month
    "LA": (PregnancyRule("Louisiana", "from month 6", ("05", "6")),),
    # me/dhhs/tanf/pregnancy_due_date_days and pregnancy_month/min
    "ME": (
        PregnancyRule(
            "Maine",
            "in the 90 days before the due date, or from month 7 if no due "
            "date is sent",
            ("05", "7"),
            entries=(_MONTH, "me_tanf_expected_delivery_date"),
            last_sentence=(
                "Or send the due date as `me_tanf_expected_delivery_date`."
            ),
        ),
    ),
    # ne/dhhs/adc/eligibility/first_pregnancy_month
    "NE": (
        PregnancyRule(
            "Nebraska", "from month 7", ("05", "7"), first_year=2016
        ),
    ),
    # nm/hca/nm_works/eligibility/minimum_pregnancy_month, from July 2024
    "NM": (
        PregnancyRule(
            "New Mexico",
            "from month 7, if the pregnancy is medically verified and the "
            "child would live with the person and qualify once born",
            ("07", "7"),
            needs=(
                "nm_works_pregnancy_medically_verified",
                "nm_works_unborn_child_eligible",
            ),
            includes_none=(
                "so this calculation includes none from July 2024 on"
            ),
            first_year=2024,
            last_year=2024,
        ),
        PregnancyRule(
            "New Mexico",
            "from month 7, if the pregnancy is medically verified and the "
            "child would live with the person and qualify once born",
            ("05", "7"),
            needs=(
                "nm_works_pregnancy_medically_verified",
                "nm_works_unborn_child_eligible",
            ),
            first_year=2025,
        ),
    ),
    # ut/dwf/fep/eligibility/months_before_due_month
    "UT": (
        PregnancyRule(
            "Utah",
            "from three months before the month of the verified due date",
            ("05", '"{year}-08-15"'),
            entries=("ut_fep_verified_due_date",),
        ),
    ),
    # wi/dcf/works/placement/arp_pregnancy_month_threshold
    "WI": (
        PregnancyRule(
            "Wisconsin",
            "from month 7, if a doctor has verified that the pregnancy is at "
            "risk and prevents work",
            ("05", "7"),
            needs=("wi_works_verified_at_risk_pregnancy",),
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
        year = self.years[0]
        month, value = rule.example
        entries = " or ".join(f"`{name}`" for name in rule.entries)
        send = (
            f"Send `{rule.entries[0]}` for each month, as in "
            f'`{{"{year}-{month}": {value.format(year=year)}}}`'
        )
        if rule.needs:
            send += ", with " + _join(f"`{name}`" for name in rule.needs)
        return " ".join(
            part
            for part in (
                f"`is_pregnant` on `people/{self.person}` came without "
                f"{entries} for {_join(self.years)}.",
                f"{rule.state} pays cash aid for a pregnancy alone "
                f"{rule.pays}, {rule.includes_none}.",
                f"{send}.",
                rule.last_sentence,
            )
            if part
        )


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

    swept = _axis_names(household)
    warnings = []
    for person, variables in people.items():
        if not isinstance(variables, dict):
            continue
        years_by_rule: dict[PregnancyRule, list[str]] = {}
        for year in _pregnant_years(variables):
            rule = _rule(_state(household, person, year), year, system)
            if rule is None or any(
                name in swept or _is_entered(name, variables, year, system)
                for name in rule.entries
            ):
                continue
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
            names = (*rule.entries, *rule.needs, *rule.mentions)
            if all(name in system.variables for name in names):
                return rule
    return None


def _pregnant_years(variables: dict) -> list[str]:
    """Return the years for which the person is entered as pregnant."""
    years = {
        year
        for year, value in _values_by_year(variables.get("is_pregnant"))
        if _is_yes(value)
    }
    return sorted(years)


def _is_entered(name: str, variables: dict, year: str, system) -> bool:
    """Whether the person has an entry that the model reads in ``year``.

    The model carries an entry over to later years, unless the variable has a
    formula.
    """
    carries_over = not getattr(system.variables[name], "formulas", None)
    return any(
        value is not None
        and (entry_year == year or (carries_over and entry_year < year))
        for entry_year, value in _values_by_year(variables.get(name))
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


def _axis_names(household: dict) -> set[str]:
    """Return the variables that the request's axes set."""
    axes = household.get("axes")
    if not isinstance(axes, list):
        return set()
    return {
        axis["name"]
        for entry in axes
        for axis in (entry if isinstance(entry, list) else [entry])
        if isinstance(axis, dict) and isinstance(axis.get("name"), str)
    }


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
