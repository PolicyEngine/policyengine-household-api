"""Check the format of the text values in a household request.

The gateway routes a request to workers of more than one model version, so it
checks only what holds for all of them: a household's text values are codes,
names, dates and written numbers. Workers check each variable's own type.
"""

from __future__ import annotations

import json
import re

_LONGEST_TEXT_VALUE = 100
_TEXT_VALUE = re.compile(r"[\w .,+\-/:&]*")
_AXES_KEY = "axes"


class HouseholdTextError(ValueError):
    """A household text value is not in a format any variable takes."""


def check_household_text(body: bytes) -> None:
    """Refuse a JSON body whose household holds text no variable takes.

    A body that isn't a JSON object is left to the worker, which reads the
    same bytes the same way. Keys and lists are not checked, since people name
    entities as they like and lists hold those names; neither are axes, whose
    fields workers check.
    """
    if not body:
        return
    try:
        payload = json.loads(body)
    except ValueError:
        return
    if not isinstance(payload, dict):
        return
    household = payload.get("household")
    if isinstance(household, dict):
        _check_values(
            {k: v for k, v in household.items() if k != _AXES_KEY},
            ("household",),
        )


def _check_values(value, path) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _check_values(item, (*path, key))
    elif isinstance(value, str) and (
        len(value) > _LONGEST_TEXT_VALUE or not _TEXT_VALUE.fullmatch(value)
    ):
        raise HouseholdTextError(
            f"Value at `{'/'.join(path)}` is not in a supported format."
        )
