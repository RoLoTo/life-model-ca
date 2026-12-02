import pytest

from life_model.api import build
from life_model.spec.builder import SpecValidationError
from life_model.tests.test_canadian_pensions import pension_scenario
from life_model.tests.test_corporate_spec import at, dollars


def sale_then_purchase():
    case = pension_scenario("2027-01", "1967-01", 60)
    person = case["people"][0]
    person["accounts"][0]["balance"] = 50_000
    person["housing"] = [
        {
            "kind": "home",
            "name": "Existing home",
            "id": "old",
            "purchase_price": 350_000,
            "current_value": 900_000,
            "value_growth_pct": 0,
            "expenses": {},
            "pmi": False,
        },
    ]
    day = at(2027, 2, 1)
    purchase = {
        "action": "buy_home",
        "id": "a-purchase",
        "at": day,
        "person": "owner",
        "home": {
            "kind": "home",
            "name": "New home",
            "id": "new",
            "purchase_price": 1_250_000,
            "value_growth_pct": 0,
            "expenses": {},
            "pmi": False,
        },
        "cash_funding": {
            "closing_costs": 25_000,
            "cash_to_keep": 10_000,
            "minimum_down_payment": 250_000,
            "mortgage_limit": 1_000_000,
            "term_years": 30,
            "rate_pct": 0,
        },
    }
    sale = {
        "action": "sell_home",
        "id": "z-sale",
        "home": "old",
        "at": day,
        "person": "owner",
        "canadian_principal_residence": True,
        "selling_cost_pct": 5,
        "same_day_order": -1,
    }
    case["events"] = [purchase, sale]
    return case


def test_designated_home_sale_funds_same_day_purchase_in_explicit_order():
    model = build(sale_then_purchase(), seed=1, checks="strict", collect="month")
    model.run()
    ledger = model.ledger.to_records()
    (sale,) = [row for row in ledger if row["kind"] == "sale" and row["cause"] == "sale of Existing home"]
    (loan,) = [row for row in ledger if row["kind"] == "borrow" and row["cause"] == "purchase of New home"]
    # Sale nets 900,000 less 45,000 in costs. After adding the 50,000 bank
    # balance and reserving 35,000 at closing, the down payment is 870,000.
    assert sale["seq"] < loan["seq"]
    assert dollars(sale["amount"]) == 855_000
    assert dollars(loan["amount"]) == 380_000
    result = model.income_tax_policy.returns[2027]
    assert result.tax.income == result.tax.total == 0


def test_ontario_home_sale_requires_an_explicit_full_designation():
    case = sale_then_purchase()
    case["events"][1].pop("canadian_principal_residence")
    with pytest.raises(SpecValidationError, match="fully exempt principal residence designation"):
        build(case, seed=1, checks="strict")


def test_taxable_secondary_home_sale_taxes_gain_independently_of_secured_debt_and_coexists_with_principal_residence():
    from decimal import Decimal
    from life_model.checks import assert_conservation
    from life_model.spec.extract import spec_from_model
    from life_model.tax.ontario import income_tax

    case = pension_scenario("2027-01", "1967-01", 60)
    person = case["people"][0]
    person["accounts"][0]["balance"] = 20_000
    person["housing"] = [
        {
            "kind": "home",
            "name": "Primary home",
            "id": "primary",
            "purchase_price": 300_000,
            "cost_basis": 300_000,
            "current_value": 800_000,
            "value_growth_pct": 0,
            "expenses": {},
            "pmi": False,
        },
        {
            "kind": "home",
            "name": "Cottage",
            "id": "cottage",
            "purchase_price": 200_000,
            "cost_basis": 210_000,
            "current_value": 400_000,
            "value_growth_pct": 0,
            "expenses": {},
            "pmi": False,
            "mortgage": {
                "schedule": "statement",
                "balance": 100_000,
                "rate_pct": 0,
                "payment_monthly": 1_000,
            },
        },
    ]
    case["events"] = [
        {
            "action": "sell_home",
            "id": "sell-primary",
            "home": "primary",
            "at": at(2027, 3, 1),
            "person": "owner",
            "canadian_principal_residence": True,
            "selling_cost_pct": 5,
        },
        {
            "action": "sell_home",
            "id": "sell-cottage",
            "home": "cottage",
            "at": at(2027, 6, 1),
            "person": "owner",
            "canadian_taxable_personal_use_sale": True,
            "selling_cost_pct": 5,
            "selling_cost_fixed": 2_000,
        },
    ]

    model = build(case, seed=1, checks="strict", collect="month")
    for _ in range(7):
        model.step()
    resumed_spec = spec_from_model(model)
    while not model.is_finished:
        model.step()
    assert_conservation(model, monthly=True)

    ledger = model.ledger.to_records()
    (cottage_cash,) = [
        row for row in ledger
        if row["kind"] == "sale" and row["cause"] == "sale of Cottage" and (row["to_account"] or "").startswith("BankAccount:")
    ]
    (cottage_payoff,) = [
        row for row in ledger
        if (row["cause"] or "").startswith("sale of Cottage") and (row["to_account"] or "").startswith("Mortgage:")
    ]
    # Gross 400,000 - selling costs 22,000 (5% + 2,000) - mortgage payoff 95,000 (after 5 x 1,000 payments) = 283,000 net cash.
    assert dollars(cottage_cash["amount"]) == 283_000
    assert dollars(cottage_payoff["amount"]) == 95_000

    # Primary gain (460,000) is exempt; cottage gain is 400,000 - 22,000 - 210,000 = 168,000
    # regardless of the 95,000 mortgage payoff.
    ret_2027 = model.income_tax_policy.returns[2027]
    expected = income_tax(Decimal("84000"), 60, year=2027, net_capital_gain=Decimal("168000"))
    assert ret_2027.tax_inputs.net_capital_gain == Decimal("168000.00")
    assert ret_2027.tax.total == expected.total
    assert ret_2027.tax.federal_amt == expected.federal_amt

    # Mid-year snapshot after the cottage sale preserves the recorded gain through year-end assessment.
    resumed = build(resumed_spec, seed=1, checks="strict", collect="month")
    resumed.run()
    assert_conservation(resumed, monthly=True)
    assert resumed.income_tax_policy.returns[2027].tax_inputs.net_capital_gain == Decimal("168000.00")
    assert resumed.income_tax_policy.returns[2027].tax.total == expected.total


def test_taxable_secondary_home_personal_use_loss_is_deemed_nil_under_ita_40_2_g_iii():
    from decimal import Decimal
    from life_model.checks import assert_conservation

    case = pension_scenario("2027-01", "1967-01", 60)
    person = case["people"][0]
    person["accounts"] = [
        {"kind": "bank", "id": "bank", "balance": 20_000, "interest_pct": 0, "primary": True},
        {
            "kind": "brokerage",
            "id": "brokerage",
            "growth_pct": 0,
            "dividend_yield_pct": 0,
            "lots": [{"value": 140_000, "cost_basis": 100_000, "security": "ETF", "units": 1000}],
        },
    ]
    person["housing"] = [
        {
            "kind": "home",
            "name": "Cottage",
            "id": "cottage",
            "purchase_price": 300_000,
            "cost_basis": 300_000,
            "current_value": 250_000,
            "value_growth_pct": 0,
            "expenses": {},
            "pmi": False,
        },
    ]
    case["events"] = [
        {
            "action": "sell_brokerage",
            "id": "sell-etf",
            "at": at(2027, 4, 1),
            "person": "owner",
            "account": "brokerage",
            "bank": "bank",
            "amount": 140_000,
        },
        {
            "action": "sell_home",
            "id": "sell-cottage-loss",
            "home": "cottage",
            "at": at(2027, 6, 1),
            "person": "owner",
            "canadian_taxable_personal_use_sale": True,
            "selling_cost_pct": 0,
        },
    ]

    model = build(case, seed=1, checks="strict", collect="month")
    model.run()
    assert_conservation(model, monthly=True)
    ret_2027 = model.income_tax_policy.returns[2027]
    # Cottage economic loss of 50,000 is deemed nil and must not offset the 40,000 brokerage gain.
    assert ret_2027.tax_inputs.net_capital_gain == Decimal("40000.00")


def test_taxable_secondary_home_sale_validation_rejects_ambiguous_or_misclassified_sales():
    case = sale_then_purchase()
    case["events"][1]["canadian_taxable_personal_use_sale"] = True
    with pytest.raises(SpecValidationError, match="at most one Canadian home sale treatment"):
        build(case, seed=1, checks="strict")

    rental_case = pension_scenario("2027-01", "1967-01", 60)
    rental_case["people"][0]["housing"] = [
        {
            "kind": "home",
            "name": "Rental",
            "id": "rental",
            "purchase_price": 200_000,
            "current_value": 300_000,
            "value_growth_pct": 0,
            "expenses": {},
            "pmi": False,
        }
    ]
    rental_case["events"] = [
        {
            "action": "convert_home_to_ontario_rental",
            "id": "convert",
            "home": "rental",
            "at": at(2027, 2, 1),
            "person": "owner",
            "market_value": 300_000,
            "monthly_rent": 2_000,
            "monthly_operating_cost": 500,
            "eligible_interest_fraction": 1,
            "full_preconversion_designation": True,
        },
        {
            "action": "sell_home",
            "id": "sell-rental-wrong-flag",
            "home": "rental",
            "at": at(2027, 6, 1),
            "person": "owner",
            "canadian_taxable_personal_use_sale": True,
            "selling_cost_pct": 0,
        },
    ]
    model = build(rental_case, seed=1, checks="strict")
    with pytest.raises(ValueError, match="Select taxable rental disposition"):
        model.run()

    non_ontario = sale_then_purchase()
    non_ontario["meta"].pop("ontario_retirement_tax")
    non_ontario["events"][1].pop("canadian_principal_residence")
    non_ontario["events"][1]["canadian_taxable_personal_use_sale"] = True
    with pytest.raises(SpecValidationError, match="requires the Ontario return policy"):
        build(non_ontario, seed=1, checks="strict")

    bad_opening = pension_scenario("2027-01", "1967-01", 60)
    bad_opening["meta"]["ontario_retirement_tax"]["opening_activity"] = {
        "property_sales": {"personal-use-sale:cottage": "-100.00"}
    }
    with pytest.raises(SpecValidationError):
        build(bad_opening, seed=1, checks="strict")
