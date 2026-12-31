"""Endpoint-integration coverage for UK /calculate.

policyengine-uk 2.43 changed its Simulation constructor and every UK
calculation 500'd for months without any test noticing; this module
keeps a UK household flowing through the local Flask endpoint (with
auth enabled) in ordinary PR CI.
"""

import json

import pytest

from policyengine_household_api.utils import get_config_value
from tests.data.uk_households import uk_household_single_adult_no_income

# A single unemployed adult aged 25+ with no housing costs receives only
# the Universal Credit standard allowance. The model applies the 2026-27
# rate to every month of 2026, so the expected value is 12 times the
# published monthly rate: gov.dwp.universal_credit.standard_allowance
# .amount.SINGLE_OLD from April 2026. Recompute if a policyengine-uk
# update changes that rate or how it is applied over the year.
UNIVERSAL_CREDIT_MONTHLY_RATE_2026_27 = 424.90
EXPECTED_UNIVERSAL_CREDIT_2026 = 12 * UNIVERSAL_CREDIT_MONTHLY_RATE_2026_27


class TestUKCalculate:
    def test_universal_credit_standard_allowance_only(self, client):
        response = client.post(
            "/uk/calculate",
            headers={
                "Content-Type": "application/json",
                "Authorization": (
                    f"Bearer {get_config_value('auth.auth0.test_token')}"
                ),
            },
            json={"household": uk_household_single_adult_no_income},
        )

        assert response.status_code == 200

        result = json.loads(response.data)
        assert result["status"] == "ok"
        assert result["message"] is None

        household = result["result"]
        universal_credit = household["benunits"]["benunit"][
            "universal_credit"
        ]["2026"]
        assert universal_credit == pytest.approx(
            EXPECTED_UNIVERSAL_CREDIT_2026, abs=0.01
        )

        # Inputs must be echoed back unchanged.
        assert household["people"]["adult"]["age"]["2026"] == 30
        assert household["people"]["adult"]["employment_income"]["2026"] == 0
