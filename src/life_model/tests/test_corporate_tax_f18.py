from datetime import date
from decimal import Decimal as D

from life_model.canada.corporate_tax import federal_business_limit_after_passive_grind, ontario_ccpc_tax
from life_model.checks import assert_conservation
from life_model.spec import dumps, loads, spec_from_model
from life_model.tests.test_corporate_spec import at, build, scenario


def _corp_spec(*, start="2027-01", end_year=2028, fye_month=9, corp_extra=None, events=None):
    spec = scenario()
    start_year = int(start[:4])
    spec["meta"].update(start_year=start_year, start=start, end_year=end_year)
    spec["meta"]["ontario_retirement_tax"].update(
        freeze_after=2027,
        settlement_dates={y: f"{y + 1}-04-30" for y in range(start_year, end_year + 1)},
    )
    spec["people"][0].pop("housing")
    spec["people"][0]["accounts"][0]["balance"] = 10000
    corp = {
        "id": "consulting",
        "name": "Synthetic Consulting",
        "shareholder": "owner",
        "cash": 0,
        "fiscal_year_end_month": fye_month,
        **(corp_extra or {}),
    }
    spec["corporations"] = [corp]
    spec["events"] = list(events or [])
    return spec


def _cevent(action, ident, when, corp_id="consulting", **fields):
    return {
        "action": action,
        "id": ident,
        "at": when,
        "person": "owner",
        "corporation": corp_id,
        **fields,
    }


def test_small_business_limit_applies_general_rates_above_500k_and_reserves_midyear():
    spec = _corp_spec(
        start="2027-01",
        end_year=2028,
        events=[
            _cevent("corporate_operating_cash", "rev-2027", at(2027, 1, 15), amount=650000),
            _cevent(
                "corporate_pay_dividend",
                "midyear-div",
                at(2027, 6, 1),
                amount=700000,
                up_to_available=True,
            ),
            _cevent("corporate_income_tax", "tax-2027", at(2027, 9, 30), settles_on="2027-11-30"),
            _cevent("corporate_operating_cash", "rev-2028", at(2028, 1, 15), amount=600000),
            _cevent("corporate_income_tax", "tax-2028", at(2028, 9, 30), settles_on="2028-11-30"),
        ],
    )
    model = build(spec)
    # Step through June 2027: midyear dividend must reserve SBD + general tax on $650k.
    for _ in range(6):
        model.step()
    corp = model.household.items["consulting"]
    # FY2027 (2026-10-01 to 2027-09-30): $500k @ 11.2% ($56,000) + $150k @ 26.5% ($39,750) = $95,750.
    expected_2027 = D("95750.00")
    assert corp.dividends_paid[2027] == D("650000.00") - expected_2027
    assert corp.cash == expected_2027
    assert corp.dividend_capacity(date(2027, 6, 15)) == D("0.00")

    model.run()
    assert corp.payables["income-tax:2027"].amount == expected_2027
    assert corp.payables["income-tax:2027"].paid
    # FY2028 (2027-10-01 to 2028-09-30): $500k @ 11.2% ($56,000) + $100k @ 26.5% ($26,500) = $82,500.
    expected_2028 = D("82500.00")
    assert corp.payables["income-tax:2028"].amount == expected_2028
    assert corp.payables["income-tax:2028"].paid
    assert corp.cash == D("600000.00") - expected_2028
    assert_conservation(model, monthly=True)


def test_federal_passive_income_grind_is_prior_year_and_leaves_ontario_sbd_intact():
    # Direct formula check around $50k threshold and $150k elimination.
    assert federal_business_limit_after_passive_grind(D(500000), D(50000)) == D("500000")
    assert federal_business_limit_after_passive_grind(D(500000), D(100000)) == D("250000.00")
    assert federal_business_limit_after_passive_grind(D(500000), D(150000)) == D("0")
    assert federal_business_limit_after_passive_grind(D(500000), D(200000)) == D("0")

    # Multi-year simulation:
    # FY2027: $100k interest (AAII) + $400k ABI -> prior AAII is $0, so FY2027 is NOT ground down.
    # FY2028: $0 interest + $400k ABI -> prior AAII is $100k, federal limit drops to $250k, Ontario stays $500k!
    # FY2029: $0 interest + $400k ABI -> prior AAII is $0, federal limit returns to $500k!
    spec = _corp_spec(
        start="2027-01",
        end_year=2029,
        corp_extra={"investment_interest_ytd": 100000},
        events=[
            _cevent("corporate_operating_cash", "rev-2027", at(2027, 2, 1), amount=400000),
            _cevent("corporate_income_tax", "tax-2027", at(2027, 9, 30), settles_on="2027-11-30"),
            _cevent("corporate_operating_cash", "rev-2028", at(2028, 2, 1), amount=400000),
            _cevent("corporate_income_tax", "tax-2028", at(2028, 9, 30), settles_on="2028-11-30"),
            _cevent("corporate_operating_cash", "rev-2029", at(2029, 2, 1), amount=400000),
            _cevent("corporate_income_tax", "tax-2029", at(2029, 9, 30), settles_on="2029-11-30"),
        ],
    )
    continuous = build(spec)
    # Step through Sep 2027 (9 months) so FY2027 closes, then snapshot and resume.
    for _ in range(9):
        continuous.step()
    corp_c = continuous.household.items["consulting"]
    # FY2027: active $400k @ 11.2% = $44,800; passive $100k @ (38 2/3% + 11.5%) = $38,666.67 + $11,500 = $50,166.67.
    expected_2027 = D("44800.00") + D("50166.67")
    assert corp_c.payables["income-tax:2027"].amount == expected_2027

    saved = loads(dumps(spec_from_model(continuous), "json"))
    assert saved.corporations[0].prior_year_passive_income == D("100000")
    resumed = build(saved.model_dump(mode="json"))

    for path in (continuous, resumed):
        path.run()
        corp = path.household.items["consulting"]
        # FY2028: federal $250k @ 9% ($22,500) + $150k @ 15% ($22,500) = $45,000; Ontario $400k @ 2.2% = $8,800.
        assert corp.payables["income-tax:2028"].amount == D("53800.00")
        assert corp.payables["income-tax:2028"].paid
        # FY2029: prior AAII is $0 -> full SBD restored: $400k @ 11.2% = $44,800.
        assert corp.payables["income-tax:2029"].amount == D("44800.00")
        assert corp.payables["income-tax:2029"].paid
        assert_conservation(path, monthly=True)


def test_full_passive_grind_with_loss_preserves_ontario_sbd_and_t2_allocation():
    # Edge case: prior AAII = $150k (federal limit = 0), ABI = $200k, AII = $20k, loss = $100k -> TI = $120k.
    # Federal: SBD base = 0, taxable interest = $20k (38 2/3%), general base = $100k (15%).
    # Ontario: SBD base = min(ABI=200k, TI=120k, limit=500k) = $120k @ 2.2% = $2,640; Ontario general = $0!
    assessment = ontario_ccpc_tax(
        D(200000),
        D(20000),
        start=date(2027, 10, 1),
        end=date(2028, 9, 30),
        available_non_capital_losses=D(100000),
        prior_year_passive_income=D(150000),
    )
    assert assessment.taxable_income == D("120000")
    assert assessment.federal_business_limit == D("0")
    assert assessment.ontario_business_limit == D("500000")
    assert assessment.federal_small_business_base == D("0")
    assert assessment.taxable_interest == D("20000")
    assert assessment.federal_general_base == D("100000")
    assert assessment.active_federal == D("15000.00")
    assert assessment.interest_federal == D("7733.33")
    assert assessment.refundable == D("6133.33")
    assert assessment.ontario_small_business_base == D("120000")
    assert assessment.active_ontario == D("2640.00")
    assert assessment.interest_ontario == D("0")
    assert assessment.total == D("25373.33")


def test_corporate_non_capital_loss_creation_fifo_use_expiry_and_replay():
    # Opening loss from FY2006 (expired in FY2027: 2027 - 2006 = 21 > 20) and FY2007 (valid in FY2027: 20 years).
    # FY2027: operating loss -$60k + interest $10k -> net income -$50k creates FY2027 loss of $50k (and AAII $10k).
    # Note: FY2007 opening loss ($15k) is unused in FY2027 and expires in FY2028 (2028 - 2007 = 21 > 20).
    # FY2028: operating profit $30k -> absorbs $30k of FY2027 loss, leaving $20k; tax = $0.
    # FY2029: operating profit $100k -> absorbs remaining $20k of FY2027 loss, taxable = $80k @ 11.2% = $8,960.
    spec = _corp_spec(
        start="2027-01",
        end_year=2029,
        corp_extra={
            "cash": 100000,
            "investment_interest_ytd": 10000,
            "non_capital_losses": {2006: 25000, 2007: 15000},
        },
        events=[
            _cevent("corporate_operating_cash", "loss-2027", at(2027, 2, 1), amount=-60000),
            _cevent("corporate_income_tax", "tax-2027", at(2027, 9, 30), settles_on="2027-11-30"),
            _cevent("corporate_operating_cash", "rev-2028", at(2028, 2, 1), amount=30000),
            _cevent("corporate_income_tax", "tax-2028", at(2028, 9, 30), settles_on="2028-11-30"),
            _cevent("corporate_operating_cash", "rev-2029", at(2029, 2, 1), amount=100000),
            _cevent(
                "corporate_pay_dividend",
                "div-2029",
                at(2029, 5, 1),
                amount=200000,
                up_to_available=True,
            ),
            _cevent("corporate_income_tax", "tax-2029", at(2029, 9, 30), settles_on="2029-11-30"),
        ],
    )
    continuous = build(spec)
    # Step through Sep 2028 (21 months) so FY2027 created $50k loss and FY2028 consumed $30k of it.
    for _ in range(21):
        continuous.step()
    corp_c = continuous.household.items["consulting"]
    assert corp_c.payables["income-tax:2027"].amount == D("0")
    assert corp_c.payables["income-tax:2028"].amount == D("0")
    assert corp_c.non_capital_losses == {2027: D("20000.00")}

    # Snapshot after partial loss use and verify exact replay.
    saved = loads(dumps(spec_from_model(continuous), "json"))
    assert saved.corporations[0].non_capital_losses == {2027: D("20000.00")}
    resumed = build(saved.model_dump(mode="json"))

    for path in (continuous, resumed):
        path.run()
        corp = path.household.items["consulting"]
        expected_2029 = D("8960.00")
        assert corp.payables["income-tax:2029"].amount == expected_2029
        assert corp.payables["income-tax:2029"].paid
        assert corp.non_capital_losses == {}
        # Mid-year dividend in May 2029 reserved only $8,960 (reflecting the $20k loss carryforward).
        assert corp.cash == D("0.00")
        assert_conservation(path, monthly=True)


def test_loss_year_passive_income_still_triggers_next_year_federal_grind():
    # Operating loss -$120k + interest $90k -> net income -$30k (creates $30k loss, $0 tax in FY2027),
    # while AAII is still $90k, reducing FY2028 federal business limit by 5 * ($90k - $50k) = $200k to $300k.
    spec = _corp_spec(
        start="2027-01",
        end_year=2028,
        corp_extra={"cash": 150000, "investment_interest_ytd": 90000},
        events=[
            _cevent("corporate_operating_cash", "loss-2027", at(2027, 2, 1), amount=-120000),
            _cevent("corporate_income_tax", "tax-2027", at(2027, 9, 30), settles_on="2027-11-30"),
            _cevent("corporate_operating_cash", "rev-2028", at(2028, 2, 1), amount=430000),
            _cevent("corporate_income_tax", "tax-2028", at(2028, 9, 30), settles_on="2028-11-30"),
        ],
    )
    model = build(spec)
    model.run()
    corp = model.household.items["consulting"]
    assert corp.payables["income-tax:2027"].amount == D("0")
    # FY2028: TI = $430k - $30k loss = $400k. Fed limit = $300k ($300k @ 9% + $100k @ 15% = $42,000).
    # Ontario limit = $500k ($400k @ 2.2% = $8,800). Total = $50,800.
    assert corp.payables["income-tax:2028"].amount == D("50800.00")
    assert corp.payables["income-tax:2028"].paid
    assert corp.non_capital_losses == {}
    assert_conservation(model, monthly=True)


def test_separate_configured_corporations_isolate_limits_passive_income_and_losses():
    spec = _corp_spec(
        start="2027-01",
        end_year=2028,
        events=[
            _cevent("corporate_operating_cash", "a-rev-2027", at(2027, 2, 1), corp_id="corp-a", amount=400000),
            _cevent("corporate_income_tax", "a-tax-2027", at(2027, 9, 30), corp_id="corp-a", settles_on="2027-11-30"),
            _cevent("corporate_operating_cash", "b-rev-2027", at(2027, 2, 1), corp_id="corp-b", amount=300000),
            _cevent("corporate_income_tax", "b-tax-2027", at(2027, 12, 31), corp_id="corp-b", settles_on="2028-02-28"),
        ],
    )
    spec["corporations"] = [
        {
            "id": "corp-a",
            "name": "Corp A",
            "shareholder": "owner",
            "cash": 0,
            "fiscal_year_end_month": 9,
            "business_limit": 300000,
            "prior_year_passive_income": 100000,
        },
        {
            "id": "corp-b",
            "name": "Corp B",
            "shareholder": "owner",
            "cash": 0,
            "fiscal_year_end_month": 12,
            "business_limit": 200000,
            "non_capital_losses": {2026: 50000},
        },
    ]
    model = build(spec)
    model.run()
    corp_a = model.household.items["corp-a"]
    corp_b = model.household.items["corp-b"]

    # Corp A: business_limit = $300k, prior AAII = $100k -> federal reduction = $300k * 50k/100k = $150k -> fed limit = $150k.
    # Federal: $150k @ 9% ($13,500) + $250k @ 15% ($37,500) = $51,000.
    # Ontario: $300k @ 2.2% ($6,600) + $100k @ 11.5% ($11,500) = $18,100. Total = $69,100.
    assert corp_a.payables["income-tax:2027"].amount == D("69100.00")
    assert corp_a.payables["income-tax:2027"].paid

    # Corp B: TI = $300k - $50k loss = $250k, business_limit = $200k, prior AAII = $0.
    # Federal: $200k @ 9% ($18,000) + $50k @ 15% ($7,500) = $25,500.
    # Ontario: $200k @ 2.2% ($4,400) + $50k @ 11.5% ($5,750) = $10,150. Total = $35,650.
    assert corp_b.payables["income-tax:2027"].amount == D("35650.00")
    assert corp_b.payables["income-tax:2027"].paid
    assert corp_b.non_capital_losses == {}
    assert_conservation(model, monthly=True)


def test_explicit_flat_rate_override_preserved_and_still_applies_loss_carryforward():
    spec = _corp_spec(
        start="2027-01",
        end_year=2027,
        corp_extra={"non_capital_losses": {2026: 100000}},
        events=[
            _cevent("corporate_operating_cash", "rev-2027", at(2027, 2, 1), amount=700000),
            _cevent("corporate_income_tax", "tax-2027", at(2027, 9, 30), settles_on="2027-11-30", rate_pct="20"),
        ],
    )
    model = build(spec)
    model.run()
    corp = model.household.items["consulting"]
    # TI = $700k - $100k loss = $600k taxed at explicit 20% flat override = $120,000.
    assert corp.payables["income-tax:2027"].amount == D("120000.00")
    assert corp.payables["income-tax:2027"].paid
    assert_conservation(model, monthly=True)
