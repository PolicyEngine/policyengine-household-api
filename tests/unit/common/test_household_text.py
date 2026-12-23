"""The gateway checks the format of a household's text values."""

import json

import pytest

from policyengine_household_common.household_text import (
    HouseholdTextError,
    check_household_depth,
    check_household_text,
)


def _body(value):
    return json.dumps(
        {"household": {"people": {"you": {"age": {"2026": value}}}}}
    ).encode()


@pytest.mark.parametrize(
    "value",
    [40, None, True, "40", "-1.5e3", "CA", "SINGLE", "06037", "2026-01-01"]
    + ["Kings County", ""],
)
def test__values_a_variable_may_take__pass(value):
    check_household_text(_body(value))


@pytest.mark.parametrize("value", ["12 apples!", "abc?", "a" * 101, "a\nb"])
def test__other_text__is_refused(value):
    with pytest.raises(HouseholdTextError) as error:
        check_household_text(_body(value))
    assert "household/people/you/age/2026" in str(error.value)
    assert value not in str(error.value)


@pytest.mark.parametrize(
    "household",
    [
        {"people": {"you": {"age": "abc?"}}},
        {"person": {"age": {"2026": "abc?"}}},
        {"age": {"2026": "abc?"}},
        {"age": "abc?"},
        {"people": {"you": {"age": {"2026": ["abc?"]}}}},
        {"people": {"members": {"age": {"2026": "abc?"}}}},
        {"households": {"home": {"members": [{"age": "abc?"}]}}},
    ]
    + [
        {"axes": [[{"name": "age", "min": 0, "max": 1} | {field: "abc?"}]]}
        for field in ("name", "period", "min", "max", "count", "index")
    ],
)
def test__every_household_shape__is_checked(household):
    with pytest.raises(HouseholdTextError):
        check_household_text(json.dumps({"household": household}).encode())


def test__an_axis_field_the_engine_does_not_read__is_left_alone():
    axis = {"name": "age", "min": 0, "max": 1, "label": "Age ($)?"}
    for axes in ([[axis]], [axis]):
        check_household_text(
            json.dumps({"household": {"axes": axes}}).encode()
        )


def _nested(levels):
    value = "abc"
    for _ in range(levels):
        value = [value]
    return value


def test__household_depth__allows_every_layout_and_no_more():
    check_household_depth({"age": _nested(19)})
    for levels in (20, 1800):
        with pytest.raises(HouseholdTextError, match="nested too deeply"):
            check_household_depth({"age": _nested(levels)})


@pytest.mark.parametrize("levels", [50, 500_000])
def test__a_deeply_nested_body__is_refused(levels):
    body = b'{"household": {"age": ' + b"[" * levels + b"]" * levels + b"}}"
    with pytest.raises(HouseholdTextError, match="nested too deeply"):
        check_household_text(body)


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"\xff\xfe\xfa",
        b"[]",
        b'{"household": null}',
        json.dumps(
            {
                "household": {
                    "people": {"Ana (parent)": {}},
                    "households": {"home": {"members": ["Ana (parent)"]}},
                    "axes": [[{"name": "age", "min": 0, "max": 1}]],
                }
            }
        ).encode(),
        json.dumps(
            {"household": {"household": {"members": "Ana (parent)"}}}
        ).encode(),
    ],
)
def test__names_and_other_bodies__are_left_to_the_worker(body):
    check_household_text(body)
