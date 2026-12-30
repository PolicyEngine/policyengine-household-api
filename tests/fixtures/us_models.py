"""Small stand-ins for two versions of the US model.

They hold only the names that the household API's name list and pregnancy
warning look at, in the places where policyengine-us 2.239.23 and 2.299.4 have
them. Workers of both versions run the same API code.
"""

from types import SimpleNamespace

OLD_VERSION = "2.239.23"
NEW_VERSION = "2.299.4"

_SHARED = {
    "age": "people",
    "employment_income": "people",
    "is_pregnant": "people",
    "current_pregnancy_month": "people",
    "medicaid_cost_group": "people",
    "msp": "people",
    "state_name": "households",
    "ctc": "tax_units",
}

_ALAMEDA = "ca_ala_general_assistance_personal_property_eligible"

_ONLY_OLD = {
    "has_co_denver_dhs_elderly_disabled": "spm_units",
    "la_school_readiness_credit_refundable": "tax_units",
    "la_school_readiness_credit_non_refundable": "tax_units",
    "la_school_readiness_credit": "tax_units",
    "la_school_readiness_credit_refundable_eligible": "tax_units",
    "or_healthier_oregon_group": "people",
    "wa_apple_health_group": "people",
    "msp_payment_was_allocated": "people",
    _ALAMEDA: "spm_units",
}

_ONLY_NEW = {
    "is_co_denver_dhs_elderly_disabled": "people",
    "la_refundable_school_readiness_credit": "tax_units",
    "la_non_refundable_school_readiness_credit": "tax_units",
    "medicaid_non_ltss_cost_group": "people",
    _ALAMEDA: "people",
    "ut_fep_verified_due_date": "people",
    "id_tafi_months_until_due": "people",
    "id_tafi_medically_unable_to_work": "people",
    "nm_works_pregnancy_medically_verified": "people",
    "nm_works_unborn_child_eligible": "people",
    "wi_works_verified_at_risk_pregnancy": "people",
    "me_tanf_expected_delivery_date": "people",
    "fl_tca_has_verified_pregnancy_work_restriction": "people",
}

# The nine names that 2.299.4 no longer has in their old places.
OLD_NAMES = dict(_ONLY_OLD)

# Variables with a formula. The model doesn't carry their entries over.
_WITH_FORMULA = {
    "ut_fep_verified_due_date",
    "fl_tca_has_verified_pregnancy_work_restriction",
}


def fake_system(places: dict[str, str]):
    """Return a system whose variables stand on the given entity plurals."""
    return SimpleNamespace(
        variables={
            name: SimpleNamespace(
                entity=SimpleNamespace(plural=plural),
                formulas={"0001-01-01": len} if name in _WITH_FORMULA else {},
            )
            for name, plural in places.items()
        },
        entities=[],
    )


old_us_model = fake_system({**_SHARED, **_ONLY_OLD})
new_us_model = fake_system({**_SHARED, **_ONLY_NEW})
uk_model = fake_system({"age": "people", "employment_income": "people"})
