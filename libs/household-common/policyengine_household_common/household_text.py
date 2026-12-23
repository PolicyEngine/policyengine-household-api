"""Check the format of the text values in a household request.

The gateway routes a request to workers of more than one model version, so it
checks only what holds for all of them: a household's text values are codes,
enum names, dates and written numbers, since every string variable the models
define is a code. Workers check each variable's own type.
"""

from __future__ import annotations

import json
import re

_LONGEST_TEXT_VALUE = 100
# A list of values by period in a named entity is five levels deep.
_DEEPEST_HOUSEHOLD = 20
_TEXT_VALUE = re.compile(r"[\w .,+\-/:&]*")
_MEMBERS_KEY = "members"


class HouseholdTextError(ValueError):
    """A household text value is not in a format any variable takes."""


def check_household_depth(household) -> None:
    """Refuse a household nested deeper than any layout goes."""
    level = [household]
    for _ in range(_DEEPEST_HOUSEHOLD + 1):
        level = [
            item
            for value in level
            if isinstance(value, (dict, list))
            for item in (value.values() if isinstance(value, dict) else value)
        ]
        if not level:
            return
    raise HouseholdTextError("The household is nested too deeply.")


def check_household_text(body: bytes) -> None:
    """Refuse a JSON body whose household holds text no variable takes.

    A body that isn't a JSON object is left to the worker, which reads the
    same bytes the same way. Names are not checked, since people name entities
    as they like: keys, and the names under ``members``, every model's one key
    for a group's people.
    """
    if not body:
        return
    try:
        payload = json.loads(body)
    except ValueError:
        return
    except RecursionError:
        raise HouseholdTextError("The request is nested too deeply.") from None
    if not isinstance(payload, dict):
        return
    household = payload.get("household")
    if isinstance(household, dict):
        check_household_depth(household)
        _check_values(household, ("household",))


def _check_values(value, path) -> None:
    if path[-1] == _MEMBERS_KEY and _is_names(value):
        return
    if isinstance(value, dict):
        for key, item in value.items():
            _check_values(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _check_values(item, (*path, str(index)))
    elif isinstance(value, str) and (
        len(value) > _LONGEST_TEXT_VALUE or not _TEXT_VALUE.fullmatch(value)
    ):
        raise HouseholdTextError(
            f"Value at `{'/'.join(path)}` is not in a supported format."
        )


def _is_names(value) -> bool:
    """Whether a group's members are one name or a list of names."""
    names = value if isinstance(value, list) else [value]
    return all(isinstance(name, str) for name in names)
