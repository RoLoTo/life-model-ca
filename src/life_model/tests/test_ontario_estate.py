from copy import deepcopy
from datetime import date
from decimal import Decimal

import pytest

from life_model.checks import assert_conservation
from life_model.spec import HouseholdSpec, spec_from_model
from life_model.tests.test_collection_completion import married_ontario, run_to
from life_model.tests.test_private_share_sale import build


def estate_spec():
    raw = married_ontario()
    owner, spouse = raw["people"]
    owner.update(age=67, birth="1958-12", mortality="fixed_age", death_age=68)
    owner["housing"] = [
        {"kind": "home", "id": "house", "purchase_price": 100_000, "value_growth_pct": 0, "pmi": False, "expenses": {}}
    ]
    owner["accounts"].append(
        {
            "kind": "private_shares",
            "id": "shares",
            "name": "Class A",
            "quantity": 50,
            "cad_basis": 2000,
            "cad_price": 100,
        }
    )
    raw["corporations"] = [{"id": "company", "name": "Company", "shareholder": "owner", "cash": 2000}]
    spouse["accounts"].append(
        {
            "kind": "brokerage",
            "id": "joint",
            "joint": True,
            "growth_pct": 0,
            "lots": [{"value": 40_000, "cost_basis": 20_000, "acquired_year": 2020}],
        }
    )
    tax = raw["meta"]["ontario_retirement_tax"][0]

    def appraisal(kind, fmv, basis, treatment="market_value", share=1):
        return {
            "on": "2026-12-01",
            "kind": kind,
            "market_value": fmv,
            "adjusted_cost_base": basis,
            "treatment": treatment,
            "beneficial_fraction": share,
        }

    tax["death_properties"] = {
        "house": appraisal("personal_residence", 500_000, 100_000, "full_principal_residence"),
        "shares": appraisal("private_shares", 10_000, 2000),
        "company": appraisal("corporate_shares", 40_000, 10_000),
        "joint": appraisal("joint_brokerage", 40_000, 20_000, share=".25"),
    }
    tax["estate_certificate"] = {"application_date": "2027-02-24", "probate_value": 100001}
    tax["estate_t3_periods"] = [
        {
            "year_end": "2027-02-28",
            "status": "graduated_rate_estate",
            "retained_interest": 5000,
            "net_capital_gain": 2000,
        }
    ]
    return raw


@pytest.mark.parametrize("capture_month", [1, 3])
def test_estate_appraisals_t3_and_replay(capture_month):
    raw = estate_spec()
    model = run_to(build(raw), 2027, capture_month)
    deceased, payer = (model.household.people[key] for key in ("owner", "spouse"))
    policy = model.ontario_taxpayers[deceased]
    assert policy.returns[2026].working_income["net_capital_gain"] == 43_000
    assert model.household.items["joint"].cost_basis == 25_000
    assert model.household.items["house"].cost_basis == 500_000
    assert model.household.items["shares"].pool.cad_basis == 10_000
    company = payer.corporations[0]
    assert company.shareholder is payer and company.shareholder_basis == 40_000 and company.cash == 2000
    snapshot = HouseholdSpec.model_validate_json(spec_from_model(model).model_dump_json())
    reopened = run_to(build(snapshot))
    run_to(model)
    (t3,) = [record for record in policy.tax_settlements() if getattr(record, "return_type", None) == "T3"]
    assert t3.amount_settled == t3.balance == Decimal("1143.00")
    assert t3.settlement == date(2027, 5, 31)
    (probate,) = [
        record
        for record in policy.tax_settlements()
        if getattr(record, "return_type", "") == "Ontario estate administration tax"
    ]
    assert probate.amount_settled == probate.balance == 765
    assert model.ontario_taxpayers[payer].returns[2027].tax_inputs.income == 0
    assert reopened.household.people["spouse"].usable_bank_balance == pytest.approx(payer.usable_bank_balance)
    for result in model, reopened:
        assert_conservation(result, monthly=True)


@pytest.mark.parametrize("capture_month", [1, 7])
def test_replay_two_estates_with_same_name_and_fiscal_year_end(capture_month):
    raw = married_ontario()
    owner, _ = raw["people"]
    owner.update(age=67, birth="1958-12", mortality="fixed_age", death_age=68)
    second = deepcopy(owner)
    second.update(id="second-estate", estate_beneficiary="spouse")
    second["accounts"][0]["id"] = "second-estate-bank"
    raw["people"].append(second)
    first_tax = raw["meta"]["ontario_retirement_tax"][0]
    period = dict(year_end="2027-06-30", status="graduated_rate_estate", retained_interest=2000)
    first_tax["estate_t3_periods"] = [period]
    raw["meta"]["ontario_retirement_tax"].append(
        dict(first_tax, owner="second-estate", estate_t3_periods=[dict(period, retained_interest=3000)])
    )

    continuous = run_to(build(raw), 2027, capture_month)
    opening = HouseholdSpec.model_validate_json(spec_from_model(continuous).model_dump_json())
    resumed = build(opening)
    for model in continuous, resumed:
        run_to(model)
        returns = {row["estate_id"]: row for row in model.result().estate_tax_returns}
        assert set(returns) == {"owner", "second-estate"}
        assert all(row["payer"] == "spouse" and Decimal(row["outstanding"]) == 0 for row in returns.values())
        assert returns["owner"]["balance"] != returns["second-estate"]["balance"]
        assert_conservation(model, monthly=True)
    assert continuous.household.people["spouse"].usable_bank_balance == pytest.approx(
        resumed.household.people["spouse"].usable_bank_balance, abs=0.005
    )


def test_ordinary_trust_uses_flat_rates_and_appraised_spouse_rollover_preserves_basis():
    raw = estate_spec()
    tax = raw["meta"]["ontario_retirement_tax"][0]
    for asset in tax["death_properties"].values():
        asset["treatment"] = "spouse_rollover"
    tax["estate_t3_periods"] = [
        {"year_end": "2026-12-31", "status": "ordinary_testamentary", "retained_interest": 1000}
    ]
    model = run_to(build(raw))
    deceased = model.household.people["owner"]
    policy = model.ontario_taxpayers[deceased]
    assert policy.returns[2026].working_income["net_capital_gain"] == 0
    assert model.household.items["house"].cost_basis == 100_000
    assert model.household.items["shares"].pool.cad_basis == 2000
    assert model.household.items["joint"].cost_basis == 20_000
    assert next(entry for entry in policy.inherited_tax_balances if entry.return_type == "T3").balance == Decimal(
        "535.30"
    )
    assert_conservation(model, monthly=True)


def test_missing_appraisal_and_ineligible_estate_periods_raise():
    raw = estate_spec()
    tax = raw["meta"]["ontario_retirement_tax"][0]
    tax["estate_t3_periods"][0]["year_end"] = "2028-06-30"
    with pytest.raises(ValueError, match="twelve months"):
        run_to(build(raw))
    tax["estate_t3_periods"].clear()
    del tax["death_properties"]["joint"]
    with pytest.raises(ValueError, match="joint"):
        run_to(build(raw))


def test_optional_assessed_returns_have_distinct_sources_deadlines_and_settlements():
    raw = estate_spec()
    tax = raw["meta"]["ontario_retirement_tax"][0]
    common = {
        "income_scope": "excluded_from_final_T1_and_T3",
        "cash_treatment": "accounted_for_separately",
        "settles_on": "2027-06-01",
        "taxable_income": 9000,
    }
    tax["optional_t1_assessments"] = [
        dict(
            common,
            return_type="T1 rights or things",
            source_ids=["unpaid-salary"],
            balance=300,
            final_notice_on="2027-10-10",
        ),
        dict(
            common,
            return_type="T1 partner or proprietor",
            source_ids=["business-stub"],
            balance=400,
            previous_fiscal_end="2026-09-30",
            eligible_self_employment_extension=True,
        ),
        dict(
            common,
            return_type="T1 income from another GRE",
            source_ids=["other-estate-slip"],
            balance=-50,
            previous_fiscal_end="2026-07-31",
        ),
    ]
    model = run_to(build(raw), 2027, 1)
    replayed = run_to(build(spec_from_model(model)))
    run_to(model)
    for result in model, replayed:
        records = {
            item.return_type: item
            for policy in result.ontario_taxpayers.values()
            for item in policy.inherited_tax_balances
            if item.optional_assessment
        }
        assert records["T1 rights or things"].filing_deadline == date(2028, 1, 10)
        assert records["T1 partner or proprietor"].filing_deadline == date(2027, 6, 15)
        assert records["T1 income from another GRE"].filing_deadline == date(2027, 6, 1)
        assert all(item.amount_settled == item.balance for item in records.values())
        assert_conservation(result, monthly=True)
    tax["optional_t1_assessments"][-1]["source_ids"] = ["unpaid-salary"]
    with pytest.raises(ValueError, match="source IDs"):
        run_to(build(raw))


def test_rental_and_joint_cash_remain_owned_without_sale_or_double_taxation():
    raw = estate_spec()
    owner, _ = raw["people"]
    owner["housing"][0]["ontario_rental"] = {
        "started_on": "2025-01-01",
        "rent_monthly": 1000,
        "operating_cost_monthly": 0,
        "eligible_interest_fraction": 0,
    }
    owner["accounts"].append({"kind": "bank", "id": "joint-bank", "balance": 1000, "interest_pct": 0, "joint": True})
    tax = raw["meta"]["ontario_retirement_tax"][0]
    tax["death_properties"]["house"].update(kind="rental_no_cca", treatment="market_value", market_value=190_000)
    tax["death_properties"]["joint-bank"] = {
        "kind": "joint_bank",
        "on": "2026-12-01",
        "market_value": 1000,
        "adjusted_cost_base": 1000,
        "beneficial_fraction": ".4",
        "treatment": "spouse_rollover",
    }
    model = run_to(build(raw))
    final = model.ontario_taxpayers[model.household.people["owner"]].returns[2026]
    assert final.working_income["net_capital_gain"] == 133_000
    assert model.household.items["house"].cost_basis == 190_000
    successor = model.household.people["spouse"]
    assert model.ontario_taxpayers[successor].returns[2027].working_income["rental_net_income"] == 12000
    assert model.household.items["joint-bank"].owner is model.household.people["spouse"]
    assert_conservation(model, monthly=True)
