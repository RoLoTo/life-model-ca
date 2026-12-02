from copy import deepcopy
from datetime import date
from decimal import Decimal as D

import pytest

from life_model.cash_funding import FundingRates
from life_model.checks import assert_conservation
from life_model.people.tax_unit import TaxUnit
from life_model.spec import HouseholdSpec, spec_from_model
from life_model.tests.test_ontario_tax import scenario
from life_model.tests.test_private_option_exercise import option_scenario
from life_model.tests.test_private_share_sale import build


def run_to(model, year=None, month=None):
    while not model.is_finished and (model.year, model.month) != (year, month):
        model.step()
    return model


def check_resume(model):
    captured = spec_from_model(model)
    reopened = HouseholdSpec.model_validate_json(captured.model_dump_json())
    resumed = build(reopened)
    return run_to(model), run_to(resumed)


def test_replay_two_rentals_with_ytd_rent_debt_and_basis():
    raw = scenario()
    owner = raw["people"][0]
    owner["accounts"][0].update(id="bank", balance=80000, interest_pct=1)
    owner["housing"] = [
        {
            "kind": "home",
            "id": name,
            "name": name,
            "purchase_price": 95000,
            "value_growth_pct": 4,
            "expenses": {},
            "pmi": False,
            "mortgage": {"original_amount": 25000, "balance": 25000, "term_years": 15, "rate_pct": 4},
        }
        for name in ("first", "second")
    ]
    raw["events"] = [
        {
            "id": name + "-rent",
            "action": "convert_home_to_ontario_rental",
            "person": "owner",
            "home": name,
            "at": {"year": 2026, "month": month, "day": 1},
            "market_value": value,
            "monthly_rent": rent,
            "monthly_operating_cost": 200,
            "annual_index_pct": 2,
            "eligible_interest_fraction": 1,
            "full_preconversion_designation": True,
        }
        for name, month, value, rent in (("first", 2, 110000, 1700), ("second", 5, 120000, 2000))
    ]
    raw["events"].append(
        {
            "id": "sell",
            "action": "sell_home",
            "person": "owner",
            "home": "second",
            "at": {"year": 2027, "month": 6, "day": 30},
            "canadian_rental_sale": True,
        }
    )
    original, resumed = check_resume(run_to(build(raw), 2026, 8))
    for model in (original, resumed):
        assert_conservation(model, monthly=True)
    original_tax = original.income_tax_policy.returns
    resumed_tax = resumed.income_tax_policy.returns
    assert [r.to_record() for r in resumed_tax.values()] == [r.to_record() for r in original_tax.values()]
    assert resumed.household.items["first"].home_value == original.household.items["first"].home_value
    assert resumed.household.people["owner"].usable_bank_balance == pytest.approx(
        original.household.people["owner"].usable_bank_balance, abs=0.005
    )


def test_replay_two_funded_options_recognizes_before_issuance_and_sale():
    raw = option_scenario(exercise_december=True)
    first = raw["events"][1]
    first.update(tax_on="2027-01-05", available_on="2027-01-05")
    raw["people"][0]["accounts"].append(
        dict(raw["people"][0]["accounts"][-1], id="second-grant", name="Second grant", quantity=100)
    )
    raw["events"].append(dict(first, id="exercise-two", grant="second-grant", quantity=100))
    raw["events"][0].update(at={"year": 2027, "month": 1, "day": 5}, quantity=4100)
    original, resumed = check_resume(run_to(build(raw), 2027, 1))
    for model in (original, resumed):
        assert_conservation(model, monthly=True)
        assert model.household.items["shares"].pool.quantity == 0
        assert model.income_tax_policy.returns[2027].working_income["option_benefit"] == D(5500)
    assert resumed.income_tax_policy.returns[2027].to_record() == original.income_tax_policy.returns[2027].to_record()
    assert (
        resumed.household.people["owner"].usable_bank_balance == original.household.people["owner"].usable_bank_balance
    )


def test_repeated_corporate_investments_redeem_and_replay_as_collection():
    raw = scenario()
    raw["corporations"] = [
        {
            "id": "company",
            "name": "Synthetic company",
            "shareholder": "owner",
            "cash": 0,
            "investments": [
                {"id": "first", "balance": 500, "annual_yield_pct": 1},
                {"id": "second", "balance": 3000, "annual_yield_pct": 5},
            ],
            "payables": {"bill": {"amount": 1000, "due": "2026-04-15", "redeem_investments": True}},
        }
    ]
    raw["events"] = [
        {
            "id": "redeem",
            "action": "corporate_investment_transfer",
            "person": "owner",
            "corporation": "company",
            "investment": "second",
            "amount": -100,
            "at": {"year": 2026, "month": 6, "day": 10},
        },
    ]
    original, resumed = check_resume(run_to(build(raw), 2026, 3))
    for model in (original, resumed):
        assert_conservation(model, monthly=True)
        company = model.household.items["company"]
        first, second = company.interest_accounts
        assert first.value < 1 and second.value > 2000
        assert company.payables["bill"].paid
        assert company.cash == 100
    assert resumed.household.items["company"].invested_cash == original.household.items["company"].invested_cash


def test_replacement_quote_follows_draw_order_and_roth_floor():
    raw = scenario()
    del raw["meta"]["ontario_retirement_tax"]
    raw["withdrawal_order"] = ["bank", "brokerage", "roth_basis", "pretax", "roth_earnings"]
    raw["withdrawal_floors"] = {"roth": 1600}
    person = raw["people"][0]
    person.update(age=50, birth="1976-01")
    person["accounts"].extend(
        [
            {"kind": "brokerage", "id": "a-expensive-first", "balance": 500, "growth_pct": 8},
            {"kind": "brokerage", "id": "z-cheap-second", "balance": 500, "growth_pct": 1},
            {"kind": "roth_ira", "id": "roth-one", "balance": 1000, "contribution_basis": 600, "growth_pct": 0},
            {"kind": "roth_ira", "id": "roth-two", "balance": 1000, "contribution_basis": 600, "growth_pct": 0},
        ]
    )
    model = build(raw)
    unit = TaxUnit.for_member(model.household.people["owner"])
    assert list(unit.funding_quotes(date(2026, 1, 1), FundingRates())) == [(500, 8), (500, 1), (400, 0)]
    assert unit._raise_cash("roth_basis", 1000) == 400
    assert model.household.items["roth-two"].balance == 1000


def married_ontario():
    raw = scenario()
    primary = raw["people"][0]
    primary.update(age=68, birth="1958-01")
    primary["accounts"][0].update(id="bank", balance=80000)
    spouse = deepcopy(primary)
    spouse.update(id="spouse", name="Synthetic spouse")
    spouse["accounts"][0]["id"] = "spouse-bank"
    raw["people"].append(spouse)
    tax = raw["meta"]["ontario_retirement_tax"]
    raw["meta"]["ontario_retirement_tax"] = [dict(tax, owner="owner"), dict(tax, owner="spouse")]
    raw["relationships"] = {"marriages": [{"spouses": ["owner", "spouse"]}]}
    return raw


def test_ontario_rrif_split_leaves_cash_and_owner_ledgers_separate():
    raw = married_ontario()
    raw["meta"]["ontario_retirement_tax"][0]["rrif_split_fraction"] = ".5"
    raw["people"][0]["accounts"].extend(
        [
            {
                "kind": "rrif",
                "id": ident,
                "balance": 100000,
                "growth_pct": 0,
                "owner_birth": "1958-01-01",
                "established_year": 2025,
            }
            for ident in ("rrif-one", "rrif-two")
        ]
    )
    raw["events"] = [
        {
            "id": "rrif-extra",
            "action": "withdraw_registered",
            "person": "owner",
            "account": "rrif-one",
            "bank": "bank",
            "amount": 5000,
            "withholding": 1200,
            "at": {"year": 2026, "month": 7, "day": 10},
        }
    ]
    model = run_to(build(raw))
    people = model.household.people
    donor = model.ontario_taxpayers[people["owner"]].returns[2026]
    recipient = model.ontario_taxpayers[people["spouse"]].returns[2026]
    assert donor.tax_inputs.income == recipient.tax_inputs.income > 0
    assert donor.tax_inputs.eligible_pension == recipient.tax_inputs.eligible_pension
    assert donor.withheld == recipient.withheld == D(600)
    assert_conservation(model, monthly=True)


@pytest.mark.parametrize("rollover", [False, True])
def test_ontario_final_return_separate_from_survivor_and_paid_in_june(rollover):
    raw = married_ontario()
    primary = raw["people"][0]
    primary.update(age=67, birth="1958-12", mortality="fixed_age", death_age=68)
    raw["meta"]["ontario_retirement_tax"][0]["spouse_rollover_at_death"] = rollover
    primary["accounts"].extend(
        [
            {
                "kind": "rrsp",
                "id": f"rrsp-{index}",
                "balance": 20000,
                "growth_pct": 0,
                "owner_birth": "1958-12-01",
                "convert_at_maturity": True,
            }
            for index in (1, 2)
        ]
    )
    primary["accounts"].append(
        {
            "kind": "brokerage",
            "id": "brokerage",
            "growth_pct": 0,
            "lots": [{"value": 40000, "cost_basis": 10000, "acquired_year": 2020}],
        }
    )
    primary["insurance"] = [
        {
            "kind": "life",
            "id": f"term-{i}",
            "policy": "term",
            "death_benefit": 1000 * i,
            "premium_monthly": 1,
            "term_years": 10,
            "beneficiary": "spouse",
        }
        for i in (1, 2)
    ]
    model = run_to(build(raw), 2027, 1)
    owner = model.household.people["owner"]
    survivor = model.household.people["spouse"]
    final = model.ontario_taxpayers[owner].returns[2026]
    assert final.settlement == date(2027, 6, 1)
    assert final.tax_inputs.income == (0 if rollover else 55000)
    assert model.household.items["brokerage"].cost_basis == (10000 if rollover else 40000)
    assert sum(a.balance for a in survivor.canadian_deferred) == (40000 if rollover else 0)
    snapshot = HouseholdSpec.model_validate_json(spec_from_model(model).model_dump_json())
    reopened = build(snapshot)
    run_to(model, 2027, 6)
    assert final.amount_settled == 0
    run_to(model)
    assert final.amount_settled == final.balance
    assert model.ontario_taxpayers[survivor].returns[2026].tax_inputs.income == 0
    run_to(reopened)
    assert reopened.household.people["spouse"].usable_bank_balance == survivor.usable_bank_balance
    assert_conservation(model, monthly=True)
    assert_conservation(reopened, monthly=True)


def test_assessed_tax_and_carried_bills_remain_distinct_for_two_owners():
    raw = married_ontario()
    for i, person in enumerate(raw["people"], 1):
        tax = raw["meta"]["ontario_retirement_tax"][i - 1]
        tax["opening_balances"] = {2025: {"balance": i * 500, "settles_on": "2026-04-30"}}
        person["unpaid_bills_debt"] = i * 100
    model = run_to(build(raw), 2026, 2)
    for i, person in enumerate(model.household.people.values(), 1):
        debts = {debt.spec_id: debt.balance for debt in person.liabilities}
        assert debts == {"unpaid_bills": 0, "assessed_tax": i * 500}
    before = model.result().ledger
    assert len(before[before["cause"] == "repay unpaid bills"]) == 2
    original, replayed = check_resume(model)
    for built in original, replayed:
        assert_conservation(built, monthly=True)
        for person in built.household.people.values():
            opening = built.ontario_taxpayers[person].opening_balances[2025]
            assert opening.amount_settled == opening.balance
            assert person.taxes_owed == 0


def test_event_opened_foreign_cash_and_reserves_enter_owner_books_and_replay():
    raw = scenario()
    raw["meta"]["ontario_retirement_tax"]["track_foreign_cash_gains"] = True
    raw["people"][0]["accounts"][0].update(id="bank", balance=10000)
    raw["events"] = []
    for i in (1, 2):
        raw["events"].extend(
            [
                {
                    "id": f"open-usd-{i}",
                    "action": "add_account",
                    "person": "owner",
                    "at": {"year": 2026, "month": 1, "day": 2 + i},
                    "account": {
                        "kind": "foreign_cash",
                        "id": f"usd-{i}",
                        "name": f"FX {i}",
                        "currency": "USD",
                        "units": 500,
                        "cad_mark": "1.25",
                        "opening_cad_basis": 500,
                    },
                },
                {
                    "id": f"reserve-{i}",
                    "action": "reserve_cash",
                    "person": "owner",
                    "bank": "bank",
                    "amount": 100,
                    "interest_pct": 1,
                    "release_on": "2026-05-01",
                    "at": {"year": 2026, "month": 2, "day": 2 + i},
                },
                {
                    "id": f"convert-{i}",
                    "action": "convert_currency",
                    "person": "owner",
                    "bank": "bank",
                    "foreign_cash": f"usd-{i}",
                    "direction": "sell_foreign",
                    "cad_rate": "1.25",
                    "at": {"year": 2026, "month": 4, "day": 10 + i},
                },
            ]
        )
    original, replayed = check_resume(run_to(build(raw), 2026, 3))
    for model in original, replayed:
        assert_conservation(model, monthly=True)
        assert model.income_tax_policy.foreign_cash_pool.units == 0
        income = model.income_tax_policy.returns[2026].working_income
        assert income["usd_fx_realized"] == 250 and income["usd_fx_reportable"] == 50
    assert original.household.items["bank"].balance == replayed.household.items["bank"].balance


def test_recurring_forecasts_match_two_annuities_social_security_and_new_vesting():
    raw = scenario()
    del raw["meta"]["ontario_retirement_tax"]
    del raw["withdrawal_order"]
    person = raw["people"][0]
    person.update(
        age=65,
        birth="1960-04",
        retirement_age=67,
        social_security={"claim_age": 66, "pia_override_monthly": 1000, "earnings_test": False},
    )
    person["jobs"] = [{"id": "job", "company": "Sponsor", "salary_annual": 24000, "end_year": 2026}]
    person["accounts"].extend(
        [
            {
                "kind": "annuity",
                "id": "insured",
                "annuity_type": "immediate",
                "balance": 0,
                "in_payout": True,
                "payout_monthly": 250,
                "cola_pct": 2,
            },
            {
                "kind": "annuity",
                "id": "funded",
                "annuity_type": "fixed",
                "balance": 1500,
                "interest_pct": 0,
                "payout_start_age": 66,
                "payout_monthly": 200,
            },
            {
                "kind": "pension",
                "id": "future",
                "company": "Sponsor",
                "vesting_years": 1,
                "years_of_service": 0,
                "benefit_annual": 3600,
                "start_age": 66,
                "job": "job",
            },
        ]
    )
    model = build(raw)
    model.step()
    owner = model.household.people["owner"]
    insured, funded, future = (model.household.items[k] for k in ("insured", "funded", "future"))
    assert len(owner.benefits) == 4
    april = date(2026, 4, 1)
    january = date(2027, 1, 1)
    assert owner.social_security.forecast_recurring_cash(april) > 0
    assert insured.forecast_recurring_cash(january) == 255
    assert funded.forecast_recurring_cash(april) == 200
    assert funded.forecast_recurring_cash(january) == 0
    assert future.forecast_recurring_cash(april) == 0
    assert future.forecast_recurring_cash(january) == 300
    run_to(model)
    ledger = model.result().ledger
    pensions = ledger[ledger["source"] == "Sponsor pension"]
    assert list(pensions["amount"]) == [300] * 12
    assert_conservation(model, monthly=True)


def test_two_health_policies_pay_both_premiums_and_choose_better_coverage():
    raw = scenario()
    del raw["meta"]["ontario_retirement_tax"]
    del raw["withdrawal_order"]
    person = raw["people"][0]
    person["accounts"][0]["balance"] = 50000
    person["healthcare"] = {"medical_costs_annual": 3600}
    person["insurance"] = [
        {
            "kind": "health",
            "id": "a-higher-cost",
            "premium_annual": 120,
            "coverage_amount": 12000,
            "deductible": 300,
            "coinsurance_pct": 50,
        },
        {
            "kind": "health",
            "id": "b-lower-cost",
            "premium_annual": 240,
            "coverage_amount": 12000,
            "deductible": 0,
            "coinsurance_pct": 10,
        },
    ]
    model = build(raw)
    model.step()
    owner = model.household.people["owner"]
    assert owner.medical_costs[0].oop_ytd == 30
    first, second = (model.household.items[key] for key in ("a-higher-cost", "b-lower-cost"))
    assert (first.stat_premiums_paid, second.stat_premiums_paid) == (120, 240)
    assert_conservation(model, monthly=True)


def test_monthly_pretax_waterfall_uses_both_instances_and_product_tax_rules():
    raw = scenario()
    del raw["meta"]["ontario_retirement_tax"]
    del raw["withdrawal_order"]
    person = raw["people"][0]
    person.update(age=50, birth="1976-01")
    for index in (1, 2):
        person["accounts"].extend(
            [
                {
                    "kind": "401k",
                    "id": f"plan-{index}",
                    "pretax_balance": 100,
                    "after_tax_balance": 100,
                    "after_tax_basis": 75,
                    "growth_pct": 0,
                },
                {
                    "kind": "traditional_ira",
                    "id": f"traditional-{index}",
                    "balance": 100,
                    "nondeductible_basis": 10,
                    "growth_pct": 0,
                },
                {
                    "kind": "inherited_pretax",
                    "id": f"inherited-{index}",
                    "balance": 100,
                    "decedent_name": "Synthetic decedent",
                },
                {"kind": "hsa", "id": f"hsa-{index}", "balance": 100, "growth_pct": 0},
            ]
        )
    raw["events"] = [
        {
            "action": "one_time_expense",
            "person": "owner",
            "amount": 950,
            "at": {"year": 2026, "month": 2, "day": 1},
        }
    ]
    model = run_to(build(raw), 2026, 3)
    owner = model.household.people["owner"]
    February = model.result().ledger
    draws = February[(February["month"] == 2) & (February["kind"] == "withdrawal")]
    assert (
        list(draws["from_account"][:4])
        == [
            f"Job401kAccount:{model.household.items['plan-1'].unique_id}",
            f"Job401kAccount:{model.household.items['plan-2'].unique_id}",
        ]
        * 2
    )
    for kind in ("Job401kAccount", "TraditionalIRA", "InheritedPretaxAccount", "HealthSavingsAccount"):
        assert len({label for label in draws["from_account"] if label.startswith(kind + ":")}) == 2
    assert owner.debt == 0
    assert 0 < owner.income.penalties_by_source["hsa_non_medical"] < 40
    assert_conservation(model, monthly=True)
