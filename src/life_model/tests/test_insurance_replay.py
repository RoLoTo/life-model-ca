"""Native restart during a covered loss and a multi-policy care episode."""

from dataclasses import replace

import pytest

from ..people.tax_unit import TaxUnit
from ..spec import build_model, dumps, loads, spec_from_model
from ..tax.household import marketplace_months
from .spec_helpers import minimal, spec_of


def _case():
    data = minimal()
    data["meta"].update(end_year=2028, seed=14)
    who = data["people"][0]
    who["birth"] = "1985-08"
    who["spending"] = {"amount_annual": 0, "growth_pct": "economy"}
    who["accounts"][0].update(id="bank", balance=500000, interest_pct=0)
    who["healthcare"] = {
        "medical_costs_annual": 18000,
        "long_term_care": True,
        "opening_care": {"months_remaining": 22, "setting": "nursing_home", "episode_starts": [[2025, 12]]},
    }
    who["insurance"] = [
        {"kind": "disability", "id": "income1", "premium_annual": 1000, "coverage_amount": 0,
         "benefit_pct": 30, "benefits_taxable": True, "elimination_months": 3},
        {"kind": "disability", "id": "income2", "premium_annual": 1200, "coverage_amount": 0,
         "benefit_pct": 20, "elimination_months": 1},
        {"kind": "ltc", "id": "care1", "premium_annual": 900, "coverage_amount": 30000,
         "benefit_growth_pct": 5, "lifetime_benefit_max": 42000, "elimination_months": 1},
        {"kind": "ltc", "id": "care2", "premium_annual": 800, "coverage_amount": 60000,
         "waive_premium_in_claim": False, "elimination_months": 7},
        {"kind": "health", "id": "silver", "premium_annual": 12000, "coverage_amount": 100000,
         "marketplace": {"slcsp_monthly": 800, "advance_monthly": "estimate"},
         "deductible": 2500, "coinsurance_pct": 25, "oop_max_annual": 3500},
        {"kind": "health", "id": "extra", "premium_annual": 4800, "coverage_amount": 50000,
         "marketplace": {"slcsp_monthly": 300, "advance_monthly": 100},
         "coverage_start_age": 41, "deductible": 3000, "coinsurance_pct": 4},
        {"kind": "life", "id": "term", "policy": "term", "death_benefit": 80000,
         "term_years": 5, "premium_monthly": 20, "premium_schedule": "yearly_increase", "premium_increase_pct": 3},
    ]
    data["events"] = [{"at": {"year": 2026, "month": 3}, "person": "alex", "action": "disability"}]
    return data


@pytest.mark.parametrize("elapsed", [4, 12, 16])
def test_open_claim_and_marketplace_replay(elapsed):
    def build(spec):
        model = build_model(spec)
        model.checks = "strict"
        return model

    continuous = build(spec_of(_case()))
    for _ in range(elapsed):
        continuous.step()
    opening = loads(dumps(spec_from_model(continuous), "json"))
    resumed = build(opening)
    assert opening.people[0].healthcare.opening_care.months_remaining > 0
    disability = [p for p in opening.people[0].insurance if p.kind == "disability"]
    assert len(disability) == 2 and all(p.opening.disability_benefit for p in disability)
    while not continuous.is_finished:
        start, restart = len(continuous.ledger), len(resumed.ledger)
        continuous.step()
        resumed.step()
        for model in (continuous, resumed):
            person = model.household.people["alex"]
            assert person.bank_account_balance > 0
        p, r = (model.household.people["alex"] for model in (continuous, resumed))
        assert r.bank_account_balance == p.bank_account_balance
        assert marketplace_months(TaxUnit.for_member(r)) == marketplace_months(TaxUnit.for_member(p))
        # The native ledger uses fresh sequence and agent IDs in each projection.
        def flows(model, offset):
            return [replace(e, seq=0, agent_id=None) for e in list(model.ledger)[offset:]]
        assert flows(resumed, restart) == flows(continuous, start)
    for year, report in r.tax_returns.items():
        assert report.premium_tax_credit_allowed > 0
        assert report.premium_tax_credit_allowed == p.tax_returns[year].premium_tax_credit_allowed
        assert report.advance_premium_tax_credit == p.tax_returns[year].advance_premium_tax_credit
    left, right = (spec_from_model(m).people[0] for m in (continuous, resumed))
    assert left.healthcare == right.healthcare
    assert left.insurance == right.insurance
    assert left.accounts == right.accounts
    assert left.opening_us_income == right.opening_us_income


def test_marketplace_combines_spouses_by_calendar_month():
    data = minimal(jobs=[])
    ann = data["people"][0]
    ann["birth"] = "1985-08"
    ann["insurance"] = [{"kind": "health", "premium_annual": 6000, "coverage_amount": 100000,
                         "coverage_start_age": 41, "marketplace": {"slcsp_monthly": 430}}]
    lee = minimal(id="lee", name="Lee", jobs=[])["people"][0]
    lee["insurance"] = [{"kind": "health", "premium_annual": 2400, "coverage_amount": 100000,
                         "marketplace": {"slcsp_monthly": 190, "advance_monthly": 100}}]
    data["people"].append(lee)
    data["relationships"] = {"marriages": [{"spouses": ["alex", "lee"]}]}
    model = build_model(spec_of(data))
    for _ in range(9):
        model.step()
    expected = [(200, 190, 100)] * 7 + [(700, 620, 100)] * 2
    for engine in (model, build_model(loads(dumps(spec_from_model(model))))):
        unit = TaxUnit.for_member(engine.household.people["alex"])
        assert marketplace_months(unit) == expected
        engine.step()
        assert marketplace_months(unit) == expected + [(700, 620, 100)]


def test_care_hazard_continues_at_same_draw_after_snapshot():
    data = minimal(age=85, retirement_age=65, jobs=[], healthcare={"long_term_care": True})
    data["meta"].update(seed=0, end_year=2039)
    data["people"][0]["accounts"][0].update(interest_pct=0, balance=5000000)
    model = build_model(spec_of(data))
    care = model.household.people["alex"].long_term_care[0]
    while not care.in_care and not model.is_finished:
        model.step()
    assert care.in_care
    replay = build_model(loads(dumps(spec_from_model(model), "json")))
    copy = replay.household.people["alex"].long_term_care[0]
    while not model.is_finished:
        model.step()
        replay.step()
        assert copy.episode_starts == care.episode_starts
        assert copy.care_months_remaining == care.care_months_remaining
        assert copy._months_this_year == care._months_this_year
        assert copy.setting.name == care.setting.name
    assert copy._stream.getstate() == care._stream.getstate()
