from decimal import Decimal

import pytest

from life_model.checks import assert_conservation
from life_model.tests.test_collection_completion import build, check_resume, married_ontario, run_to


def election_case(donor, withheld=1200):
    raw = married_ontario()
    raw["people"][0].update(age=67, birth="1958-08", mortality="fixed_age", death_age=68)
    election = {"donor": donor, "married_months": 6, "fraction": ".5"}
    if donor == "survivor":
        election.update(survivor_annual_eligible=8000, survivor_annual_withheld=withheld)
    raw["meta"]["ontario_retirement_tax"][0]["death_year_rrif_elections"] = {2026: election}
    i = int(donor == "survivor")
    raw["people"][i]["accounts"].append({
        "kind": "rrif", "id": "fund", "balance": 8000, "growth_pct": 0,
        "owner_birth": raw["people"][i]["birth"] + "-01", "established_year": 2026,
    })
    raw["events"] = [{
        "id": "pay", "action": "withdraw_registered", "account": "fund", "bank": ["bank", "spouse-bank"][i],
        "person": ["owner", "spouse"][i], "amount": 8000, "withholding": 1200,
        "at": {"year": 2026, "month": 10 if i else 7, "day": 10},
    }]
    return raw


@pytest.mark.parametrize("donor, deceased_income, deceased_withheld", [
    ("deceased", 5000, 750), ("survivor", 2000, 300),
])
def test_death_year_rrif_elections_and_survivor_replay(donor, deceased_income, deceased_withheld):
    initial = run_to(build(election_case(donor)), 2026, 9)
    final = initial.ontario_taxpayers[initial.household.people["owner"]].returns[2026]
    assert final.tax_inputs.income == final.tax_inputs.eligible_pension == deceased_income
    assert final.withheld == deceased_withheld
    for model in check_resume(initial):
        spouse = model.household.people["spouse"]
        ret = model.ontario_taxpayers[spouse].returns[2026]
        assert ret.tax_inputs.income == ret.tax_inputs.eligible_pension == 8000 - deceased_income
        assert ret.withheld == Decimal(1200 - deceased_withheld)
        assert_conservation(model, monthly=True)


def test_surviving_donor_requires_matching_annual_slips():
    with pytest.raises(ValueError, match="annual RRIF slip inputs"):
        run_to(build(election_case("survivor", withheld=1500)))


def test_final_capital_loss_method_b_preserves_income_test_for_oas():
    raw = married_ontario()
    raw["people"][0].update(age=67, birth="1958-08", mortality="fixed_age", death_age=68)
    raw["people"][0]["accounts"].append({
        "kind": "brokerage", "id": "shares", "growth_pct": 0,
        "lots": [{"value": 30000, "cost_basis": 60000, "acquired_year": 2020}],
    })
    raw["events"] = [{
        "id": "slips", "person": "owner", "action": "ontario_tax_statement",
        "taxable_interest": 110000, "oas_benefits": 7000, "at": {"year": 2026, "month": 3, "day": 1},
    }]
    settings = raw["meta"]["ontario_retirement_tax"][0]
    settings["final_loss_prior_deductions"] = 4000
    settings["oas_recovery_thresholds"] = {2026: 100000}
    model = run_to(build(raw))
    final = model.ontario_taxpayers[model.household.people["owner"]].returns[2026]
    assert final.tax.oas_recovery == 2550
    assert final.working_income["final_net_capital_loss_available"] == 11000
    assert final.tax.income == final.tax.taxable_income == 103450
    assert_conservation(model, monthly=True)
