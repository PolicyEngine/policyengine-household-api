"""Warn when a pregnancy comes without the month that a state's rule reads.

In ten states, cash aid for a pregnancy alone depends on the month of the
pregnancy. From policyengine-us 2.299.4 the model follows those rules, so
``is_pregnant`` alone is not enough there. The warning names the missing entry
and never changes a result.
"""

import re
from dataclasses import dataclass

FIRST_MODEL_VERSION = [2, 299, 4]

_MONTH = "current_pregnancy_month"


@dataclass(frozen=True)
class PregnancyRule:
    """What one state's formulas in policyengine-us 2.299.4 read."""

    code: str
    fips: int
    state: str
    # Any one of these gives the month of the pregnancy.
    entries: tuple[str, ...] = (_MONTH,)
    also_reads: tuple[str, ...] = ()
    # Entries of an earlier rule that still count in part of the first year.
    earlier_entries: tuple[str, ...] = ()
    note: str = ""
    # The first calendar year of the rule, which lasts until the state's next.
    first_year: int = 0


PREGNANCY_RULES = (
    PregnancyRule("DE", 10, "Delaware"),
    PregnancyRule(
        "FL",
        12,
        "Florida",
        also_reads=("fl_tca_has_verified_pregnancy_work_restriction",),
    ),
    PregnancyRule("HI", 15, "Hawaii"),
    PregnancyRule(
        "ID",
        16,
        "Idaho",
        entries=("id_tafi_months_until_due",),
        also_reads=("id_tafi_medically_unable_to_work",),
        first_year=2022,
    ),
    PregnancyRule(
        "ID",
        16,
        "Idaho",
        also_reads=("id_tafi_medically_unable_to_work",),
        earlier_entries=("id_tafi_months_until_due",),
        note=" Before July 2026, `id_tafi_months_until_due` counts instead.",
        first_year=2026,
    ),
    PregnancyRule("LA", 22, "Louisiana"),
    PregnancyRule(
        "ME", 23, "Maine", entries=(_MONTH, "me_tanf_expected_delivery_date")
    ),
    PregnancyRule("NE", 31, "Nebraska", first_year=2016),
    PregnancyRule(
        "NM",
        35,
        "New Mexico",
        also_reads=(
            "nm_works_pregnancy_medically_verified",
            "nm_works_unborn_child_eligible",
        ),
        first_year=2024,
    ),
    PregnancyRule("UT", 49, "Utah", entries=("ut_fep_verified_due_date",)),
    PregnancyRule(
        "WI",
        55,
        "Wisconsin",
        also_reads=("wi_works_verified_at_risk_pregnancy",),
    ),
)


def detect_pregnancy_warnings(
    household: dict, system, country_id: str, model_version: str | None
) -> list[str]:
    """Return one warning for each pregnant person and rule without an entry.

    ``household`` comes from ``read_number_inputs``, so its numbers are numbers.
    ``system`` is the running model, which has to know the names that the
    warning gives.
    """
    version = [int(part) for part in re.findall(r"\d+", model_version or "")]
    if country_id != "us" or version < FIRST_MODEL_VERSION:
        return []

    axes = _axis_targets(household)
    warnings = []
    for index, (person, variables) in enumerate(household["people"].items()):
        given = {
            (name, year)
            for name, period_map in variables.items()
            for year, _ in _by_year(period_map)
        } | {(name, year) for name, year, place in axes if place == index}
        years = {
            year
            for year, value in _by_year(variables.get("is_pregnant"))
            if str(value).strip().lower() in ("true", "1", "1.0")
        }
        missing: dict[PregnancyRule, list[str]] = {}
        for year in sorted(years):
            rule = _rule(_state(household, person, year), int(year), system)
            if rule is None:
                continue
            names = rule.entries
            if int(year) == rule.first_year:
                names += rule.earlier_entries
            if not any((name, year) in given for name in names):
                missing.setdefault(rule, []).append(year)
        warnings += [
            _message(person, rule_years, rule)
            for rule, rule_years in missing.items()
        ]
    return warnings


def _message(person: str, years: list[str], rule: PregnancyRule) -> str:
    entries = " or ".join(f"`{name}`" for name in rule.entries)
    also_reads = " and ".join(f"`{name}`" for name in rule.also_reads)
    return (
        f"`is_pregnant` on `people/{person}` came without {entries} for "
        f"{', '.join(years)}. In {rule.state}, cash aid for a pregnancy alone "
        f"depends on the month of the pregnancy. Send {entries} with a key "
        f"for each month, such as `{years[0]}-08`.{rule.note}"
        + (f" The rule also reads {also_reads}." if also_reads else "")
    )


def _rule(state, year: int, system) -> PregnancyRule | None:
    """Return the state's rule in a year. A state is given by code or FIPS."""
    rules = [
        rule
        for rule in PREGNANCY_RULES
        if state in (rule.code, rule.fips)
        and rule.first_year <= year
        and all(
            name in system.variables for name in rule.entries + rule.also_reads
        )
    ]
    return rules[-1] if rules else None


def _state(household: dict, person: str, year: str):
    """Return the state that the request gives for a person's home."""
    homes = household.get("households") or {}
    for home in homes.values():
        # The model puts everyone into the only household of a request.
        if len(homes) == 1 or person in home.get("members", []):
            # The order in which the model reads them.
            for name in (
                "state_code",
                "state_code_str",
                "state_name",
                "state_fips",
            ):
                for entry_year, value in _by_year(home.get(name)):
                    if entry_year == year:
                        return value
    return None


def _by_year(period_map) -> list[tuple[str, object]]:
    """Return each value entered, with the year in which its period starts."""
    if not isinstance(period_map, dict):
        return []
    return [
        (match.group(), value)
        for period, value in period_map.items()
        if value is not None and (match := re.search(r"\d{4}", period))
    ]


def _axis_targets(household: dict) -> list[tuple]:
    """Return the variable, year and place in its group that each axis sets."""
    return [
        (axis["name"], match.group(), axis.get("index") or 0)
        for entry in household.get("axes") or []
        for axis in (entry if isinstance(entry, list) else [entry])
        if (match := re.search(r"\d{4}", str(axis.get("period"))))
    ]
