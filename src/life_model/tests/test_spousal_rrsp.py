from decimal import Decimal as D

import pytest

from life_model.checks import assert_conservation
from life_model.spec import spec_from_model
from life_model.tax.ontario import income_tax
from life_model.tests.test_collection_completion import married_ontario, run_to
from life_model.tests.test_private_share_sale import build


def event(action, person, account, year, month, amount, **kwargs):
    return dict(action=action, id=f"{account}-{year}-{month}", person=person,
                at=dict(year=year, month=month, day=15), account=account,
                bank="bank" if person == "owner" else "spouse-bank", amount=amount, **kwargs)


def spousal_scenario():
    raw = married_ontario()
    giver, annuitant = raw["people"]
    giver.update(age=74, birth="1952-01", rrsp_room={"available": 10000, "deduction_limits": {2026: 10000}})
    annuitant["rrsp_room"] = {"available": 1800, "deduction_limits": {2026: 1800}}
    for ident in ("deposit-plan", "draw-plan", "ordinary"):
        annuitant["accounts"].append({
            "kind": "rrsp", "id": ident, "owner_birth": "1958-01-01", "balance": 20000,
            "growth_pct": 0, "convert_at_maturity": True,
            "spousal_contributor": None if ident == "ordinary" else "owner",
        })
    raw["meta"]["ontario_retirement_tax"][0]["opening_spousal_rrsp"] = {"premiums": {2024: 1000, 2025: 2500}}
    raw["events"] = [
        event("withdraw_registered", "spouse", "draw-plan", 2026, 3, 6000, withholding=800),
        event("withdraw_registered", "spouse", "ordinary", 2026, 5, 2000, withholding=100),
        event("rrsp_contribute", "owner", "deposit-plan", 2026, 9, 5000, deduction_year=2026),
        event("withdraw_registered", "spouse", "draw-plan", 2027, 2, 5500, withholding=550),
    ]
    return raw


def taxpayer(model, who):
    return model.ontario_taxpayers[model.household.people[who]]


def test_spousal_cash_room_calendar_pool_and_withholding_resume():
    original = run_to(build(spousal_scenario()), 2026, 10)
    assert original.household.people["owner"].rrsp_room.available == 5000
    assert original.household.people["spouse"].rrsp_room.available == 1800
    reopened = build(spec_from_model(original))
    for model in (original, reopened):
        run_to(model)
        donor, recipient = taxpayer(model, "owner"), taxpayer(model, "spouse")
        assert donor.rrsp_deductions[2026] == 5000
        assert donor.returns[2026].tax.income == 1000
        assert recipient.returns[2026].tax.income == 2000
        assert donor.returns[2027].tax.income == 2500
        assert recipient.returns[2027].tax.income == 3000
        assert donor.returns[2026].withheld == 0
        assert recipient.returns[2026].withheld == 900
        assert_conservation(model, monthly=True)


def test_rrif_minimum_remains_with_annuitant_and_rrsp_draws_use_pool_first():
    raw = spousal_scenario()
    raw["people"][1]["accounts"].append({
        "kind": "rrif", "id": "fund", "owner_birth": "1958-01-01", "balance": 22000,
        "growth_pct": 0, "established_year": 2025, "spousal_contributor": "owner",
    })
    raw["events"].insert(0, event("withdraw_registered", "spouse", "fund", 2026, 1, 4000, withholding=200))
    model = run_to(build(raw))
    donor, recipient = taxpayer(model, "owner"), taxpayer(model, "spouse")
    assert donor.returns[2026].tax_inputs.eligible_pension == 2500
    assert donor.returns[2026].tax.income == 3500
    assert donor.returns[2027].tax.income == 0
    gross = recipient.returns[2026].tax.income
    assert recipient.returns[2026].tax_inputs.eligible_pension == gross - 2000
    assert gross > 3000
    assert recipient.returns[2026].withheld == 1100
    assert_conservation(model, monthly=True)


def test_ordinary_spouse_credit_after_attribution():
    raw = spousal_scenario()
    raw["people"][0]["accounts"].append({
        "kind": "rrif", "id": "own-fund", "owner_birth": "1952-01-01", "balance": 80000,
        "growth_pct": 0, "established_year": 2026,
    })
    raw["events"].append(event("withdraw_registered", "owner", "own-fund", 2026, 10, 45000, withholding=0))
    raw["meta"]["ontario_retirement_tax"][0]["spouse_credit_years"] = [2026]
    model = run_to(build(raw))
    result = taxpayer(model, "owner").returns[2026]
    assert result.tax_inputs.supported_spouse_income == 2000
    without = income_tax(D(46000), 74, year=2026, eligible_pension=D(45000))
    assert without.federal - result.tax.federal == D("2023.28")
    assert without.ontario - result.tax.ontario == D("511.67")
    assert_conservation(model, monthly=True)


def test_two_spouse_credit_claimants_fail():
    raw = married_ontario()
    for settings in raw["meta"]["ontario_retirement_tax"]:
        settings["spouse_credit_years"] = [2026]
    with pytest.raises(ValueError, match="one claimant"):
        run_to(build(raw))


def test_first_sixty_day_deduction_revises_prior_spouse_credit_but_attribution_uses_cash_year():
    raw = spousal_scenario()
    raw["events"] = [
        event("withdraw_registered", "spouse", "draw-plan", 2026, 11, 12000, withholding=100),
        event("rrsp_contribute", "owner", "deposit-plan", 2027, 2, 5000, deduction_year=2026),
        event("withdraw_registered", "spouse", "deposit-plan", 2027, 3, 12000, withholding=100),
    ]
    raw["meta"]["ontario_retirement_tax"][1]["spouse_credit_years"] = [2026]
    model = run_to(build(raw))
    contributor, annuitant = taxpayer(model, "owner"), taxpayer(model, "spouse")
    assert contributor.returns[2026].tax_inputs.income == 3500
    assert contributor.returns[2026].tax.income == 0
    assert contributor.returns[2027].tax.income == 5000
    assert annuitant.returns[2026].tax_inputs.supported_spouse_income == 0
    assert annuitant.returns[2027].tax.income == 7000
    assert_conservation(model, monthly=True)


def test_contributor_death_year_exempts_earlier_cash_withdrawals():
    raw = spousal_scenario()
    raw["events"] = [raw["events"][0]]
    raw["people"][0].update(age=73, birth="1952-12", mortality="fixed_age", death_age=74)
    model = run_to(build(raw))
    assert taxpayer(model, "owner").returns[2026].tax.income == 0
    assert taxpayer(model, "spouse").returns[2026].tax.income == 6000
    assert_conservation(model, monthly=True)


def test_mixed_t2205_and_t1032_slips_use_eligible_withholding():
    raw = spousal_scenario()
    raw["people"][1]["accounts"].append({
        "kind": "rrif", "id": "fund", "owner_birth": "1958-01-01", "balance": 18000,
        "growth_pct": 0, "established_year": 2026, "spousal_contributor": "owner",
    })
    raw["events"] = [event("withdraw_registered", "spouse", "fund", 2026, 6, 7000, withholding=700)]
    raw["meta"]["ontario_retirement_tax"][1].update(rrif_split_fraction=".5", eligible_rrif_withholding={2026: 350})
    model = run_to(build(raw))
    assert taxpayer(model, "owner").returns[2026].withheld == 175
    assert taxpayer(model, "spouse").returns[2026].withheld == 525
    assert_conservation(model, monthly=True)


def test_spousal_registered_target_accounts_for_attribution_plateau():
    raw = spousal_scenario()
    raw["events"] = [
        event("withdraw_registered", "spouse", "draw-plan", 2026, 3, 14000,
              taxable_income_target=2500, withholding=0),
    ]
    model = run_to(build(raw))
    assert taxpayer(model, "owner").returns[2026].tax.income == 3500
    assert taxpayer(model, "spouse").returns[2026].tax.income == 2500
    assert model.household.items["draw-plan"].balance == 14000
    assert_conservation(model, monthly=True)
