"""Month-end allocation through the household and direct liability APIs."""

import unittest
from copy import deepcopy
from dataclasses import replace
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from ..checks import assert_conservation
from ..debt.credit_card import CreditCard
from ..lifeevents import LifeEvent
from ..model import EventKind
from ..spec import build_household, spec_from_model, validate_spec
from .spec_helpers import fixture_config, spec_of
from .test_mortgage_prepayment_caps import capped_inputs


def inputs(**policy):
    raw = capped_inputs()
    raw["meta"]["accepted_warnings"] = ["fixed_growth"]
    person = raw["people"][0]
    person["accounts"] += [
        {"kind": "brokerage", "id": "invest", "balance": 0, "growth_pct": 5},
        {"kind": "tfsa", "id": "tfsa", "balance": 0, "growth_pct": 6},
    ]
    person["tfsa_room"] = {"available": 1500, "annual_limits": {}}
    person["cash_allocation"] = {
        "targets": [{"id": name} for name in ("home", "tfsa", "invest")],
        **policy,
    }
    return raw


def ontario(raw):
    raw["meta"]["ontario_retirement_tax"] = {"province": "ON", "settlement_dates": {2026: "2027-04-30"}}
    return raw


def without_tfsa(raw):
    for person in raw["people"]:
        person["accounts"] = [account for account in person.get("accounts", []) if account["kind"] != "tfsa"]
        person.pop("tfsa_room", None)
    return raw


def build(raw):
    built = build_household(spec_of(raw), config=fixture_config())
    built.model.checks = "strict"
    return built


def allocations(built):
    return built.model.event_log.of_kind(EventKind.CASH_ALLOCATION)


class TestCashAllocation(unittest.TestCase):
    def test_explicit_order_spills_past_privilege_and_tfsa_room(self):
        built = build(ontario(inputs(order=["home", "tfsa", "invest"], cash_floor=80000)))
        built.model.step()
        self.assertEqual(built.items["home"].mortgage.principal, 109000)
        self.assertEqual(built.items["tfsa"].balance, 1500)
        self.assertEqual(built.items["invest"].balance, 7500)
        self.assertEqual(built.items["bank"].balance, 80000)
        self.assertEqual(built.items["reserve"].balance, 20000)
        self.assertEqual(allocations(built)[0].amount, 19000)
        assert_conservation(built.model, monthly=True)

    def test_after_tax_order_and_cash_cutoff(self):
        raw = inputs(cash_floor=98000, targets=[{"id": "invest"}, {"id": "home"}, {"id": "bridge"}, {"id": "tfsa"}])
        person = raw["people"][0]
        person["accounts"][0]["interest_pct"] = 3
        person["debts"] = [
            {
                "kind": "bridge_line",
                "id": "bridge",
                "name": "Bridge",
                "credit_limit": 5000,
                "rate_pct": 2,
                "drawn_principal": 1000,
                "accrued_through": "2026-01-01",
            }
        ]
        built = build(ontario(raw))
        built.model.step()
        self.assertEqual(built.items["tfsa"].balance, 1250)
        self.assertEqual(built.items["invest"].balance, 0)
        targets = allocations(built)[0].details["targets"]
        self.assertEqual([target["id"] for target in targets], ["tfsa", "invest", "bridge", "home"])
        self.assertEqual([target["reason"] for target in targets[2:]], ["below_cash", "below_cash"])

    def test_grace_balance_has_zero_effective_cost(self):
        raw = inputs(targets=None)
        raw["people"][0]["accounts"][0]["interest_pct"] = 1
        built = build(without_tfsa(raw))
        owner = built.people["alex"]
        owner.cash_allocation = type(owner.cash_allocation)()
        card = CreditCard(owner, name="Card", credit_limit=2000, rate_pct=20)
        built.life_events.add(
            LifeEvent(2026, "Purchase", lambda: card.charge(100, grace=True), month=1, day=2, stage="post_step")
        )
        built.model.step()
        self.assertEqual(card.balance, 100)
        self.assertEqual(card.effective_rate_pct, 0)

    def test_reserves_and_target_windows(self):
        raw = inputs(
            order=["home", "invest", "tfsa"],
            cash_floor=2000,
            buffer_months=2,
            reserve_rrsp_fraction=0.5,
            reserves=[{"amount": 5000, "until": "2026-01-31"}],
            targets=[
                {
                    "id": "home",
                    "start": "2026-01-31",
                    "end": "2026-03-31",
                    "months": [1, 3],
                    "cash_fraction": 0.1,
                    "amount_cap": 12000,
                },
                {"id": "tfsa", "start": "2026-02-01"},
                {"id": "invest", "cash_fraction": 0.5},
            ],
        )
        person = raw["people"][0]
        person["spending"]["amount_annual"] = 12000
        person["rrsp_room"] = {"available": 8000, "deduction_limits": {2026: 8000}}
        person["accounts"].append(
            {
                "kind": "rrsp",
                "id": "rrsp",
                "balance": 0,
                "growth_pct": 0,
                "owner_birth": "1986-01-01",
                "convert_at_maturity": False,
            }
        )
        built = build(ontario(raw))
        built.model.step()
        event = allocations(built)[0]
        self.assertEqual(event.details["buffer"], 4000)
        self.assertEqual(event.details["surplus"], 83000)
        self.assertEqual(event.details["rrsp_reserve"], 4000)
        self.assertEqual([target["amount"] for target in event.details["targets"]], [8300, 37350, 0])
        self.assertEqual(event.details["targets"][-1]["reason"], "out_of_window")
        built.model.step()
        event = allocations(built)[1]
        self.assertEqual(event.details["dated_reserves"], 0)
        self.assertEqual(event.details["targets"][0]["reason"], "out_of_window")
        self.assertEqual(event.details["targets"][-1]["amount"], 1500)
        built.model.step()
        event = allocations(built)[2]
        self.assertEqual(event.details["targets"][0]["amount"], 1667.5)
        self.assertEqual(event.details["targets"][-1]["reason"], "no_room")

    def test_tax_holdback_is_frozen_before_the_first_target(self):
        raw = inputs(order=["home", "tfsa", "invest"], reserve_ontario_tax=True)
        raw["meta"]["ontario_retirement_tax"] = {"province": "ON", "settlement_dates": {2026: "2027-04-30"}}
        built = build(raw)
        with patch.object(built.model.income_tax_policy, "cash_reserve_for_tax", side_effect=[5000]) as reserve:
            built.model.step()
        reserve.assert_called_once_with()
        self.assertEqual(built.items["bank"].balance, 5000)
        self.assertEqual(allocations(built)[0].details["tax_holdback"], 5000)

    def test_sale_after_retirement_is_deployed_after_bills(self):
        raw = inputs(order=["invest"], cash_floor=100000, targets=[{"id": "invest"}])
        person = raw["people"][0]
        person["retirement_age"] = person["age"]
        person["housing"].append({"kind": "home", "id": "sale", "purchase_price": 200000, "expenses": {}})
        raw["events"] = [
            {
                "action": "sell_home",
                "home": "sale",
                "person": "alex",
                "selling_cost_pct": 0,
                "at": {"year": 2026, "month": 2, "day": 28},
            }
        ]
        built = build(without_tfsa(raw))
        built.model.step()
        built.model.step()
        self.assertEqual(built.items["invest"].balance, 198000)
        self.assertEqual(built.items["bank"].balance, 100000)
        self.assertEqual([event.amount for event in allocations(built)], [0, 198000])

    def test_cross_owner_prepayment_and_round_trip(self):
        raw = inputs(order=["home"], targets=[{"id": "home", "amount_cap": 400}])
        person = raw["people"][0]
        raw["people"].append(
            {
                "id": "sam",
                "name": "Sam",
                "age": 40,
                "retirement_age": 65,
                "housing": person.pop("housing"),
                "spending": {"amount_annual": 0},
                "accounts": [{"kind": "bank", "balance": 5000}],
            }
        )
        built = build(without_tfsa(raw))
        policy = spec_from_model(built.model).people[0].cash_allocation
        self.assertEqual(policy, spec_of(raw).people[0].cash_allocation)
        home = built.items["home"]
        payer = built.people["alex"]
        self.assertEqual(home.mortgage.prepay(100, date(2026, 1, 1), payer=payer), 100)
        self.assertEqual(payer.stat_housing_costs, 100)
        self.assertEqual(home.person.stat_housing_costs, 0)
        built.model.step()
        self.assertEqual(payer.stat_housing_costs, 500)
        self.assertEqual(home.person.stat_housing_costs, 1000)
        self.assertEqual(payer.usable_bank_balance, 99500)
        self.assertEqual(home.person.usable_bank_balance, 4000)
        self.assertEqual(home.mortgage.principal, 118500)

    def test_year_end_source_bank_matches_legacy_sweep(self):
        raw = inputs(
            order=["invest"],
            cash_floor=10000,
            targets=[{"id": "invest", "timing": "year_end", "source_bank": "bank"}],
            reserve_ontario_tax=True,
        )
        raw["meta"].update(
            start="2026-12", ontario_retirement_tax={"province": "ON", "settlement_dates": {2026: "2027-04-30"}}
        )
        raw["people"][0]["accounts"][0].update(interest_pct=5, balance=5_000_000)
        raw["people"][0]["accounts"].append({"kind": "bank", "id": "extra", "balance": 25000})
        built = build(raw)
        person = raw["people"][0]
        del person["cash_allocation"]
        person["savings_policy"] = {
            "cash_floor": 10000,
            "sweep_to": "invest",
            "source_bank": "bank",
            "reserve_ontario_tax": True,
        }
        legacy = build(raw)
        for candidate in (built, legacy):
            candidate.model.step()
        for key in ("bank", "extra", "invest"):
            self.assertEqual(built.items[key].balance, legacy.items[key].balance)
        (event,) = allocations(built)
        self.assertEqual(event.amount, built.items["invest"].balance)
        self.assertGreater(event.details["tax_holdback"], 0)
        transfer = next(entry for entry in built.model.ledger.to_records() if entry["cause"] == "cash allocation")
        self.assertEqual(transfer["stage"], "on_year_end")

    def test_ontario_rate_discounts_brokerage_and_fully_taxable_cash(self):
        raw = inputs(cash_floor=80000)
        raw["meta"]["ontario_retirement_tax"] = {"province": "ON", "settlement_dates": {2026: "2027-04-30"}}
        raw["people"][0]["accounts"][0]["interest_pct"] = 4
        built = build(raw)
        with patch.object(built.model.income_tax_policy, "projected_marginal_rate", return_value=0.4):
            built.model.step()
        (event,) = allocations(built)
        self.assertAlmostEqual(event.details["cash_rate_pct"], 0.6 * built.items["bank"].expected_annual_yield_pct)
        self.assertEqual(event.details["targets"][0]["rate_pct"], 6)
        self.assertEqual(event.details["targets"][1]["rate_pct"], 4)

    def test_target_reserves_match_month_end_prepayment(self):
        raw = inputs(
            order=["home"],
            cash_floor=80000,
            targets=[
                {
                    "id": "home",
                    "cash_fraction": 0.5,
                    "months": [1],
                    "reserves": [{"amount": 2000, "until": "2026-01-31"}],
                }
            ],
        )
        raw["meta"]["ontario_retirement_tax"] = {"province": "ON", "settlement_dates": {2026: "2027-04-30"}}
        built = build(raw)
        del raw["people"][0]["cash_allocation"]
        raw["events"] = [
            {
                "action": "prepay_mortgage",
                "home": "home",
                "person": "alex",
                "cash_floor": 82000,
                "cash_fraction": 0.5,
                "at": {"year": 2026, "month": 1, "day": 31},
            }
        ]
        legacy = build(raw)
        for candidate in (built, legacy):
            candidate.model.step()
        self.assertEqual(built.items["home"].mortgage.principal, legacy.items["home"].mortgage.principal)
        self.assertEqual(built.items["bank"].balance, legacy.items["bank"].balance)
        self.assertEqual(allocations(built)[0].amount, 8500)

    def test_debt_can_be_prepaid_from_a_bank_titled_to_a_joint_owner(self):
        raw = inputs(order=["home"], targets=[{"id": "home", "amount_cap": 100}])
        person = raw["people"][0]
        person["accounts"][0].update(balance=0)
        raw["people"].append(
            {
                "id": "sam",
                "name": "Sam",
                "age": 40,
                "birth": "1986-01",
                "retirement_age": 65,
                "accounts": [{"kind": "bank", "id": "joint", "joint": True, "balance": 5000}],
            }
        )
        raw["relationships"] = {"marriages": [{"spouses": ["alex", "sam"]}]}
        built = build(without_tfsa(raw))
        built.model.step()
        self.assertEqual(built.items["joint"].balance, 3900)
        self.assertEqual(allocations(built)[0].amount, 100)

    def test_conflicting_policies_and_unknown_target(self):
        raw = inputs(targets=[{"id": "missing"}])
        findings = validate_spec(raw)
        self.assertTrue(any("missing" in finding.message for finding in findings if finding.level == "error"))
        raw["people"][0]["savings_policy"] = {"cash_floor": 0, "sweep_to": "invest"}
        findings = validate_spec(raw)
        self.assertTrue(any("savings_policy" in finding.message for finding in findings if finding.level == "error"))

    def test_us_tax_holdback_matches_legacy_lump_sum_prepayment(self):
        from .test_mortgage_prepayment import taxable_prepayment_inputs

        raw = taxable_prepayment_inputs(6, 30)
        raw["meta"]["end_year"] = 2026
        legacy = build(raw)
        raw["events"] = []
        raw["people"][0]["cash_allocation"] = {"order": ["home"], "targets": [{"id": "home", "months": [6]}]}
        built = build(raw)
        for candidate in (legacy, built):
            candidate.model.run()
        (prepay,) = legacy.model.event_log.of_kind(EventKind.MORTGAGE_PREPAYMENT)
        (allocated,) = [event for event in allocations(built) if event.amount]
        self.assertEqual(prepay.amount, 15440)
        self.assertEqual(allocated.amount, prepay.amount)
        self.assertEqual(allocated.details["tax_holdback"], prepay.details["tax_holdback"])
        self.assertEqual(built.items["bank"].balance, legacy.items["bank"].balance)

    def test_stochastic_rank_uses_expected_apy(self):
        raw = inputs(targets=[{"id": "invest", "amount_cap": 500}])
        person = raw["people"][0]
        person["accounts"] = [a for a in person["accounts"] if a["kind"] != "tfsa"]
        del person["tfsa_room"]
        person["accounts"][0]["interest_pct"] = "economy"
        person["accounts"][-1]["growth_pct"] = "economy"
        raw["meta"]["seed"] = 3
        raw["economy"] = {
            "mode": "stochastic",
            "stochastic": {"equity_mean_pct": 4, "equity_vol_pct": 30, "cash_yield_mean_pct": 3},
        }
        built = build(raw)
        built.model.step()
        (event,) = allocations(built)
        self.assertNotAlmostEqual(built.model.economy.equity_return(2026), 4)
        self.assertEqual(event.details["targets"][0]["rate_pct"], 4)
        self.assertAlmostEqual(event.details["cash_rate_pct"], 100 * ((1 + 0.03 / 12) ** 12 - 1))
        self.assertEqual(event.amount, 500)

    def test_direct_explicit_order_requires_matching_target_ids(self):
        from ..cash_allocation import CashAllocationPolicy, CashAllocationTarget

        with self.assertRaisesRegex(ValueError, "explicit cash allocation order"):
            CashAllocationPolicy(order=["missing"])
        with self.assertRaisesRegex(ValueError, "explicit cash allocation order"):
            CashAllocationPolicy(order=["missing"], targets=[CashAllocationTarget(id="home")])

    def test_deductible_mortgage_uses_one_real_marginal_rate_per_year(self):
        raw = ontario(
            inputs(
                cash_floor=1_800_000,
                reserve_ontario_tax=True,
                targets=[{"id": "home", "amount_cap": 100}, {"id": "invest", "taxable_fraction": 0, "amount_cap": 100}],
            )
        )
        raw["meta"]["end_year"] = 2027
        raw["meta"]["ontario_retirement_tax"]["settlement_dates"][2027] = "2028-04-30"
        person = raw["people"][0]
        person["tfsa_room"]["annual_limits"][2027] = 7000
        person["accounts"][0].update(balance=2_000_000, interest_pct=4)
        person["housing"][0]["mortgage"]["rate_pct"] = 6
        raw["events"] = [
            {
                "action": "convert_home_to_ontario_rental",
                "person": "alex",
                "home": "home",
                "at": {"year": 2026, "month": 1, "day": 1},
                "market_value": 200000,
                "monthly_rent": 1000,
                "monthly_operating_cost": 0,
                "eligible_interest_fraction": 1,
                "full_preconversion_designation": True,
            }
        ]
        built = build(raw)
        tax = built.model.income_tax_policy
        with patch.object(tax, "_tax_inputs", wraps=tax._tax_inputs) as tax_inputs:
            built.model.step()
        self.assertEqual(tax_inputs.call_count, 1)
        first = allocations(built)[0].details
        mortgage = built.items["home"].mortgage
        rate = first["marginal_rate"]
        self.assertGreater(rate, 0.2)
        self.assertGreater(mortgage.effective_rate_pct, 5)
        self.assertEqual([t["id"] for t in first["targets"]], ["invest", "home"])
        self.assertAlmostEqual(first["targets"][1]["rate_pct"], mortgage.effective_rate_pct * (1 - rate))
        for _ in range(11):
            built.model.step()
        self.assertEqual({e.details["marginal_rate"] for e in allocations(built)}, {rate})
        settled = tax.returns[2026]
        incremental = replace(settled.tax_inputs, income=settled.tax_inputs.income + 100).calculate(Decimal(0))
        built.model.step()
        self.assertEqual(
            allocations(built)[-1].details["marginal_rate"], float((incremental.total - settled.tax.total) / 100)
        )
        assert_conservation(built.model, monthly=True)

    def test_same_day_bridge_then_mortgage_matches_sorted_legacy_events(self):
        raw = ontario(
            inputs(
                order=["bridge", "home"],
                cash_floor=97500,
                targets=[{"id": "home"}, {"id": "bridge"}],
            )
        )
        raw["people"][0]["debts"] = [
            {
                "kind": "bridge_line",
                "id": "bridge",
                "name": "Bridge",
                "credit_limit": 5000,
                "rate_pct": 0,
                "drawn_principal": 1000,
                "accrued_through": "2026-01-01",
            }
        ]
        legacy = deepcopy(raw)
        del legacy["people"][0]["cash_allocation"]
        at = {"year": 2026, "month": 1, "day": 31}
        legacy["events"] = [
            {"action": "prepay_mortgage", "person": "alex", "home": "home", "at": at, "cash_floor": 97500},
            {
                "action": "prepay_bridge",
                "person": "alex",
                "bridge": "bridge",
                "at": at,
                "cash_floor": 97500,
                "same_day_order": -5,
            },
        ]
        new, old = build(raw), build(legacy)
        new.model.step()
        old.model.step()
        expected = old.model.event_log.of_kind(EventKind.BRIDGE_PREPAYMENT, EventKind.MORTGAGE_PREPAYMENT)
        self.assertEqual([e.kind for e in expected], [EventKind.BRIDGE_PREPAYMENT, EventKind.MORTGAGE_PREPAYMENT])
        self.assertEqual([t["amount"] for t in allocations(new)[0].details["targets"]], [e.amount for e in expected])
        self.assertEqual(new.items["home"].mortgage.principal, old.items["home"].mortgage.principal)
        self.assertEqual(new.items["bank"].balance, old.items["bank"].balance)

    def test_survivor_allocates_to_inherited_mortgage(self):
        raw = without_tfsa(inputs(order=["home"], targets=[{"id": "home", "amount_cap": 500}]))
        alex = raw["people"][0]
        alex.update(mortality="fixed_age", death_age=40)
        raw["people"].append(
            {
                "id": "sam",
                "name": "Sam",
                "age": 40,
                "birth": "1986-01",
                "retirement_age": 65,
                "accounts": [{"kind": "bank", "id": "sam-bank", "balance": 5000}],
                "cash_allocation": alex.pop("cash_allocation"),
            }
        )
        raw["relationships"] = {"marriages": [{"spouses": ["alex", "sam"]}]}
        built = build(raw)
        built.model.step()
        home = built.items["home"]
        self.assertTrue(built.people["alex"].is_deceased)
        self.assertIs(home.person, built.people["sam"])
        self.assertEqual(home.mortgage.principal, 118500)
        self.assertEqual(allocations(built)[0].amount, 500)

    def test_sold_home_cannot_fund_and_snapshot_prunes_its_target(self):
        raw = ontario(inputs(order=["home"], targets=[{"id": "home"}], reserve_ontario_tax=True))
        raw["events"] = [
            {
                "action": "sell_home",
                "person": "alex",
                "home": "home",
                "selling_cost_pct": 0,
                "canadian_principal_residence": True,
                "at": {"year": 2026, "month": 1, "day": 31},
            }
        ]
        built = build(raw)
        with patch.object(built.model.income_tax_policy, "cash_reserve_for_tax") as holdback:
            built.model.step()
        holdback.assert_not_called()
        (event,) = allocations(built)
        self.assertEqual(event.amount, 0)
        self.assertEqual(event.details["targets"][0]["reason"], "unavailable")
        extracted = spec_from_model(built.model)
        self.assertEqual(extracted.people[0].cash_allocation.targets, [])
        self.assertEqual(extracted.people[0].cash_allocation.order, [])
        self.assertFalse([finding for finding in validate_spec(extracted) if finding.level == "error"])

    def test_overlapping_prepayment_warns_and_ontario_reserve_requires_owner(self):
        raw = ontario(inputs(order=["home"], targets=[{"id": "home"}], reserve_ontario_tax=True))
        raw["events"] = [
            {
                "action": "prepay_mortgage",
                "person": "alex",
                "home": "home",
                "at": {"year": 2026, "month": 1, "day": 31},
            }
        ]
        findings = validate_spec(raw)
        self.assertEqual([f.level for f in findings if f.code == "cash_allocation_prepayment_overlap"], ["warning"])
        raw["people"].append(
            {
                "id": "sam",
                "name": "Sam",
                "age": 40,
                "birth": "1986-01",
                "retirement_age": 65,
                "accounts": [{"kind": "bank", "balance": 5000}],
                "cash_allocation": raw["people"][0].pop("cash_allocation"),
            }
        )
        raw["relationships"] = {"marriages": [{"spouses": ["alex", "sam"]}]}
        self.assertTrue(
            any(
                f.level == "error" and f.path == "people[1].cash_allocation.reserve_ontario_tax"
                for f in validate_spec(raw)
            )
        )


class TestCashAllocationReadiness(unittest.TestCase):
    def rate_inputs(self):
        raw = ontario(inputs(cash_floor=1_500_000, targets=[{"id": "invest", "amount_cap": 1}]))
        raw["meta"]["end_year"] = 2027
        raw["meta"]["ontario_retirement_tax"]["settlement_dates"][2027] = "2028-04-30"
        person = raw["people"][0]
        person["tfsa_room"]["annual_limits"][2027] = 7000
        person["accounts"][0].update(balance=2_000_000, interest_pct=4)
        return raw

    def test_opening_march_lump_is_not_annualized(self):
        raw = self.rate_inputs()
        raw["people"][0]["cash_allocation"]["targets"][0]["start"] = "2026-03-31"
        raw["people"][0]["accounts"].append(
            {
                "kind": "rrsp",
                "id": "rrsp",
                "balance": 70000,
                "growth_pct": 0,
                "owner_birth": "1986-01-01",
                "convert_at_maturity": False,
            }
        )
        raw["events"] = [
            {
                "action": "withdraw_registered",
                "person": "alex",
                "account": "rrsp",
                "bank": "bank",
                "amount": 60000,
                "at": {"year": 2026, "month": 3, "day": 10},
            }
        ]
        built = build(raw)
        for _ in range(13):
            built.model.step()
        self.assertAlmostEqual(
            allocations(built)[2].details["marginal_rate"],
            allocations(built)[12].details["marginal_rate"],
            delta=0.01,
        )

    def test_opening_partial_year_uses_elapsed_projection_months(self):
        raw = self.rate_inputs()
        full = build(raw)
        raw["meta"]["start"] = "2026-10"
        partial = build(raw)
        for run in (full, partial):
            run.model.step()
        first_rate = lambda run: allocations(run)[0].details["marginal_rate"]
        self.assertGreater(first_rate(full), 0.2)
        self.assertEqual(first_rate(full), first_rate(partial))

    def test_first_ranked_sweep_annualizes_partial_opening_year_after_settlement(self):
        raw = self.rate_inputs()
        full = build(raw)
        full.model.step()
        raw["meta"]["start"] = "2026-10"
        raw["people"][0]["cash_allocation"]["targets"][0]["timing"] = "year_end"
        partial = build(raw)
        for _ in range(3):
            partial.model.step()
        runner = partial.model._cash_allocation_runner
        _, rate = runner.marginal_rates[partial.people["alex"]]
        self.assertEqual(rate, allocations(full)[0].details["marginal_rate"])
        self.assertEqual(allocations(partial)[-1].details["marginal_rate"], rate)

    def test_opening_year_to_date_statement_uses_january(self):
        raw = self.rate_inputs()
        raw["meta"]["start"] = "2026-10"
        raw["people"][0]["accounts"][0]["interest_pct"] = 0
        raw["events"] = [
            {
                "id": "reported",
                "person": "alex",
                "action": "ontario_tax_statement",
                "taxable_interest": 60_000,
                "at": {"year": 2026, "month": 10, "day": 1},
            }
        ]
        built = build(raw)
        built.model.step()
        tax = built.model.income_tax_policy
        draft = tax.allocation_draft_return()
        annualized = replace(draft.tax_inputs, income=Decimal(72_000))
        expected = tax._incremental_rate(annualized, Decimal(0), annualized.calculate(Decimal(0)))
        self.assertEqual(allocations(built)[0].details["marginal_rate"], expected)

    def test_resumed_projection_retains_prior_return_rate(self):
        continuous = build(self.rate_inputs())
        for _ in range(14):
            continuous.model.step()
        snapshot = spec_from_model(continuous.model)
        self.assertIn(2026, snapshot.meta.ontario_retirement_tax.opening_balances)
        resumed = build_household(snapshot, config=fixture_config())
        for run in (continuous, resumed):
            run.model.step()
        self.assertEqual(
            allocations(continuous)[-1].details["marginal_rate"], allocations(resumed)[0].details["marginal_rate"]
        )

    def test_multi_person_reserves_only_for_ontario_owner(self):
        raw = ontario(inputs(reserve_ontario_tax=True))
        raw["meta"]["ontario_retirement_tax"]["owner"] = "alex"
        raw["people"].append(
            {
                "id": "sam",
                "name": "Sam",
                "age": 40,
                "retirement_age": 65,
                "spending": {"amount_annual": 0},
                "accounts": [{"kind": "bank", "balance": 1}],
            }
        )
        built = build(raw)
        built.model.run()
        self.assertEqual(built.model.income_tax_policy.owner, built.people["alex"])
        self.assertIn(2026, built.model.income_tax_policy.returns)
        raw["people"][1]["cash_allocation"] = {"reserve_ontario_tax": True}
        self.assertTrue(any(f.level == "error" and "reserve_ontario_tax" in f.path for f in validate_spec(raw)))

    def test_liquidity_covers_deficits_before_a_dated_contribution(self):
        raw = ontario(inputs(order=["bridge"], targets=[{"id": "bridge"}], cash_floor=1000))
        person = raw["people"][0]
        person["housing"] = [{"kind": "home", "id": "sale", "purchase_price": 20000, "expenses": {}}]
        person["accounts"][0]["balance"] = 0
        person["rrsp_room"] = {"available": 5000, "deduction_limits": {2026: 5000}}
        person["accounts"].append(
            {
                "kind": "rrsp",
                "id": "rrsp",
                "balance": 0,
                "growth_pct": 0,
                "owner_birth": "1986-01-01",
                "convert_at_maturity": False,
            }
        )
        person["debts"] = [
            {
                "kind": "bridge_line",
                "id": "bridge",
                "name": "Bridge",
                "credit_limit": 30000,
                "rate_pct": 0,
                "drawn_principal": 25000,
                "accrued_through": "2026-01-01",
            }
        ]
        raw["events"] = [
            {
                "action": "sell_home",
                "home": "sale",
                "person": "alex",
                "selling_cost_pct": 0,
                "canadian_principal_residence": True,
                "at": {"year": 2026, "month": 6, "day": 15},
            },
            *(
                {
                    "action": "one_time_expense",
                    "person": "alex",
                    "amount": 1000,
                    "at": {"year": 2026, "month": m, "day": 1},
                }
                for m in range(7, 10)
            ),
            {
                "action": "rrsp_contribute",
                "person": "alex",
                "account": "rrsp",
                "bank": "bank",
                "amount": 5000,
                "deduction_year": 2026,
                "at": {"year": 2026, "month": 10, "day": 1},
            },
        ]
        with self.assertRaisesRegex(ValueError, "RRSP"):
            build(raw).model.run()
        person["cash_allocation"]["liquidity"] = {"lookahead_months": 12}
        built = build(raw)
        self.assertEqual(spec_from_model(built.model).people[0].cash_allocation, spec_of(raw).people[0].cash_allocation)
        built.model.run()
        june = allocations(built)[5]
        self.assertEqual(june.details["liquidity_reserve"], 8000)
        self.assertEqual(june.amount, 11000)
        self.assertEqual(built.items["rrsp"].balance, 5000)
        assert_conservation(built.model, monthly=True)

    def test_buffer_uses_bills_from_scheduled_spending(self):
        raw = ontario(inputs(buffer_months=2, order=["invest"], targets=[{"id": "invest"}]))
        raw["events"] = [
            {
                "action": "one_time_expense",
                "person": "alex",
                "amount": 1250,
                "at": {"year": 2026, "month": 1, "day": 1},
            }
        ]
        built = build(raw)
        built.model.step()
        (event,) = allocations(built)
        self.assertEqual(event.details["buffer"], 4500)
        self.assertEqual(built.items["bank"].balance, 4500)

    def test_december_year_end_uses_fresh_holdback_after_bridge_payment(self):
        raw = ontario(
            inputs(
                order=["bridge", "invest"],
                reserve_ontario_tax=True,
                cash_floor=1000,
                targets=[
                    {"id": "bridge", "amount_cap": 100},
                    {"id": "invest", "timing": "year_end"},
                ],
            )
        )
        raw["meta"]["start"] = "2026-12"
        raw["people"][0]["debts"] = [
            {
                "kind": "bridge_line",
                "id": "bridge",
                "name": "Bridge",
                "credit_limit": 5000,
                "rate_pct": 0,
                "drawn_principal": 1000,
                "accrued_through": "2026-12-01",
            }
        ]
        built = build(raw)
        tax = built.model.income_tax_policy

        def estimate():
            return 300 if 2026 in tax.returns else 500

        with patch.object(tax, "cash_reserve_for_tax", side_effect=estimate) as holdback:
            built.model.step()
        self.assertEqual(holdback.call_count, 2)
        event = allocations(built)[0]
        self.assertEqual(event.details["tax_holdback"], 500)
        self.assertEqual(event.details["year_end_tax_holdback"], 300)
        self.assertEqual(event.details["year_end_surplus"], event.details["year_end_cash_before"] - 1300)
        self.assertEqual(event.details["targets"][0]["amount"], 100)
        self.assertEqual(built.items["bank"].balance, 1300)


class TestLiquidityReview(unittest.TestCase):
    def raw(self, **options):
        raw = ontario(
            inputs(order=["invest"], targets=[{"id": "invest"}], liquidity={"lookahead_months": 12}, **options)
        )
        raw["people"][0]["accounts"][0]["balance"] = 152000
        return raw

    def rrsp(self, raw, *, amount=30000, month=2):
        person = raw["people"][0]
        person["rrsp_room"] = {"available": 30000, "deduction_limits": {2026: 30000}}
        person["accounts"].append(
            {
                "kind": "rrsp",
                "id": "rrsp",
                "balance": 0,
                "growth_pct": 0,
                "owner_birth": "1986-01-01",
                "convert_at_maturity": False,
            }
        )
        raw["events"].append(
            {
                "action": "rrsp_contribute",
                "person": "alex",
                "account": "rrsp",
                "bank": "bank",
                "amount": amount,
                "deduction_year": 2026,
                "at": {"year": 2026, "month": month, "day": 1},
            }
        )

    def first(self, raw):
        built = build(raw)
        built.model.step()
        return allocations(built)[0].details

    def test_sale_proceeds_and_removed_home_bills_fund_later_contribution(self):
        raw = self.raw()
        raw["people"][0]["housing"][0]["expenses"] = {"hoa_monthly": 100}
        raw["events"] = [
            {
                "action": "sell_home",
                "home": "home",
                "person": "alex",
                "selling_cost_pct": 0,
                "canadian_principal_residence": True,
                "at": {"year": 2026, "month": 2, "day": 1},
            }
        ]
        self.rrsp(raw, month=3)
        self.assertEqual(self.first(raw)["liquidity_reserve"], 0)

    def test_same_day_sale_can_fund_a_cash_closing(self):
        raw = self.raw()
        raw["events"] = [
            {
                "action": "sell_home",
                "home": "home",
                "person": "alex",
                "selling_cost_pct": 0,
                "same_day_order": -1,
                "canadian_principal_residence": True,
                "at": {"year": 2026, "month": 2, "day": 1},
            },
            {
                "action": "buy_home",
                "person": "alex",
                "home": {"kind": "home", "id": "new-home", "purchase_price": 200000, "expenses": {}},
                "cash_funding": {
                    "closing_costs": 1000,
                    "cash_floor": 10000,
                    "minimum_down_payment": 40000,
                    "mortgage_limit": 160000,
                    "term_years": 20,
                    "rate_pct": 0,
                },
                "at": {"year": 2026, "month": 2, "day": 1},
            },
        ]
        built = build(raw)
        built.model.step()
        self.assertEqual(allocations(built)[0].details["liquidity_reserve"], 0)
        self.assertEqual(built.items["bank"].balance, 0)
        built.model.step()
        self.assertTrue(built.items["home"].sold)
        self.assertEqual(built.items["new-home"].down_payment, 70000)
        assert_conservation(built.model, monthly=True)

    def closing(self, month, down):
        return {
            "action": "buy_home",
            "person": "alex",
            "home": {"kind": "home", "id": "new-home", "purchase_price": 600000, "expenses": {}},
            "cash_funding": {
                "closing_costs": 0,
                "cash_floor": 0,
                "minimum_down_payment": down,
                "mortgage_limit": 600000 - down,
                "term_years": 20,
                "rate_pct": 0,
            },
            "at": {"year": 2026, "month": month, "day": 1},
        }

    def sale(self, month):
        return {
            "action": "sell_home",
            "home": "home",
            "person": "alex",
            "selling_cost_pct": 0,
            "same_day_order": -1,
            "canadian_principal_residence": True,
            "at": {"year": 2026, "month": month, "day": 1},
        }

    def test_sale_and_later_same_day_rrsp_use_schedule_order(self):
        raw = self.raw()
        raw["events"] = [self.sale(2)]
        self.rrsp(raw, month=2)
        self.assertEqual(self.first(raw)["reserved_cash"], 0)

    def test_same_day_currency_sale_after_closing_cannot_fund_it(self):
        from .test_foreign_cash import foreign_account, fx_event

        raw = self.raw()
        raw["people"][0]["housing"] = []
        account = foreign_account()
        account.update(units=60000, cad_mark=60000)
        raw["people"][0]["accounts"].append(account)
        sale = fx_event(2026, 2, 1, "1", direction="sell_foreign", units=60000)
        sale.update(person="alex", same_day_order=1)
        raw["events"] = [dict(self.closing(2, 60000), same_day_order=-1), sale]
        self.assertEqual(self.first(raw)["reserved_cash"], 60000)

    def test_partial_closing_earmark_overlaps_required_cash(self):
        raw = self.raw(cash_floor=10000, reserves=[{"until": "2026-02-28", "amount": 50000}])
        home = raw["people"][0]["housing"][0]
        home.update(purchase_price=100000)
        home.pop("mortgage")
        closing = self.closing(3, 150000)
        closing["cash_funding"]["cash_floor"] = 10000
        raw["events"] = [self.sale(3), closing]
        self.assertEqual(self.first(raw)["reserved_cash"], 60000)

    def test_projected_bridge_debt_reduces_the_secured_sale_proceeds(self):
        raw = self.raw(cash_floor=10000)
        home = raw["people"][0]["housing"][0]
        home.update(purchase_price=500000, current_value=500000)
        home["mortgage"].update(original_amount=200000, term_months=240)
        self.add_monthly_bridge(raw, limit=250000, principal=0, rate=0)
        raw["people"][0]["debts"][0]["home"] = "home"
        closing = self.closing(4, 400000)
        closing["cash_funding"]["cash_floor"] = 10000
        raw["events"] = [
            {
                "action": "pay_mortgage_at_maturity",
                "person": "alex",
                "home": "home",
                "bridge": "bridge",
                "interest_due": 0,
                "cash_floor": 10000,
                "at": {"year": 2026, "month": 2, "day": 1},
            },
            self.sale(4),
            closing,
        ]
        built = build(raw)
        for _ in range(4):
            built.model.step()
        self.assertTrue(built.items["home"].sold)
        self.assertGreaterEqual(built.items["new-home"].down_payment, 400000)
        assert_conservation(built.model, monthly=True)

    def corporate_dividend(self, *, start="2026-01", fiscal_end=12, corporate_cash=50000, amount=50000):
        raw = self.raw()
        raw["meta"]["start"] = start
        raw["people"][0]["housing"] = []
        raw["corporations"] = [
            {
                "id": "corp",
                "name": "Example",
                "shareholder": "alex",
                "cash": corporate_cash,
                "fiscal_year_end_month": fiscal_end,
                "active_tax_rate_pct": 20,
            }
        ]
        dividend = {
            "action": "corporate_pay_dividend",
            "id": "dividend",
            "person": "alex",
            "corporation": "corp",
            "amount": amount,
            "up_to_available": True,
            "at": {"year": 2026, "month": 2, "day": 15},
        }
        raw["events"] = [dividend]
        return raw, dividend

    def test_scheduled_bridge_draw_and_partial_repayment_are_in_the_sale_quote(self):
        raw = self.raw()
        home = raw["people"][0]["housing"][0]
        home.update(purchase_price=100000)
        home.pop("mortgage")
        self.add_monthly_bridge(raw, limit=40000, principal=0, rate=0)
        raw["people"][0]["debts"][0]["home"] = "home"
        raw["events"] = [
            {
                "action": "draw_bridge",
                "person": "alex",
                "bridge": "bridge",
                "amount": 40000,
                "at": {"year": 2026, "month": 2, "day": 1},
            },
            {
                "action": "repay_bridge",
                "person": "alex",
                "bridge": "bridge",
                "amount": 20000,
                "at": {"year": 2026, "month": 3, "day": 1},
            },
            self.sale(4),
            self.closing(4, 150000),
        ]
        built = build(raw)
        for _ in range(4):
            built.model.step()
        self.assertEqual(allocations(built)[0].details["reserved_cash"], 50000)
        self.assertEqual(built.items["bridge"].balance, 0)
        assert_conservation(built.model, monthly=True)

    def test_deferred_funding_quote_prices_the_tax_difference_from_the_plan(self):
        from ..cash_funding import FundingRates

        raw = self.raw()
        self.rrsp(raw)
        raw["people"][0]["accounts"][-1].update(balance=50000, growth_pct=5)
        built = build(raw)
        rrsp = built.items["rrsp"]
        rates = built.model.income_tax_policy.forecast_funding_rates(2026, Decimal(30000), Decimal(130000), 0)
        self.assertGreater(rates.ordinary, rates.planned_ordinary)
        (quote,) = rrsp.funding_quotes(date(2026, 1, 31), rates)
        (same_bracket,) = rrsp.funding_quotes(date(2026, 1, 31), FundingRates(0.3, 0.3))
        self.assertGreater(quote.cost_pct, same_bracket.cost_pct)
        self.assertEqual(same_bracket.cost_pct, 5)

    def test_capped_dividend_respects_the_corporate_withdrawal_floor(self):
        raw, _ = self.corporate_dividend(corporate_cash=100000)
        raw["withdrawal_order"] = ["bank", "brokerage", "corporate_dividend", "tax_free", "pretax"]
        raw["corporations"][0]["shortfall_dividends_from"] = "2026-01-01"
        self.rrsp(raw, amount=50000, month=3)
        raw["people"][0]["rrsp_room"] = {"available": 50000, "deduction_limits": {2026: 50000}}
        built = build(raw)
        built.people["alex"].withdrawal_floors["corporate_dividend"] = 80000
        for _ in range(3):
            built.model.step()
        self.assertEqual(allocations(built)[0].details["reserved_cash"], 30000)
        self.assertEqual(built.items["rrsp"].balance, 50000)
        assert_conservation(built.model, monthly=True)

    def test_capped_dividend_reserves_tax_across_the_corporate_year_end(self):
        raw, dividend = self.corporate_dividend(start="2026-08", fiscal_end=9, amount=80000)
        dividend["at"]["month"] = 10
        raw["events"] += [
            {
                "action": "corporate_operating_cash",
                "id": "sale",
                "person": "alex",
                "corporation": "corp",
                "amount": 30000,
                "at": {"year": 2026, "month": 8, "day": 15},
            },
            {
                "action": "corporate_income_tax",
                "id": "tax",
                "person": "alex",
                "corporation": "corp",
                "rate_pct": 20,
                "settles_on": "2026-11-30",
                "at": {"year": 2026, "month": 9, "day": 30},
            },
        ]
        self.rrsp(raw, amount=80000, month=11)
        raw["people"][0]["rrsp_room"] = {"available": 80000, "deduction_limits": {2026: 80000}}
        self.assertEqual(self.first(raw)["reserved_cash"], 6000)

    def test_capped_dividend_deducts_scheduled_corporate_cash_outflows(self):
        raw, _ = self.corporate_dividend()
        raw["events"] += [
            {
                "action": "corporate_payroll",
                "id": "pay",
                "person": "alex",
                "corporation": "corp",
                "gross": 20000,
                "withholding": 5000,
                "ei_insurable": False,
                "remits_on": "2026-03-15",
                "at": {"year": 2026, "month": 2, "day": 1},
            },
            {
                "action": "corporate_charitable_gift",
                "id": "gift",
                "person": "alex",
                "corporation": "corp",
                "charity": "Example",
                "amount": 3000,
                "at": {"year": 2026, "month": 2, "day": 2},
            },
            {
                "action": "corporate_operating_cash",
                "id": "expense",
                "person": "alex",
                "corporation": "corp",
                "amount": -2000,
                "at": {"year": 2026, "month": 2, "day": 3},
            },
        ]
        self.rrsp(raw, amount=60000, month=3)
        raw["people"][0]["rrsp_room"] = {"available": 60000, "deduction_limits": {2026: 60000}}
        details = self.first(raw)
        self.assertGreater(details["reserved_cash"], 20000)

    def test_scheduled_dividend_is_netted_for_personal_tax(self):
        raw, _ = self.corporate_dividend(corporate_cash=100000, amount=100000)
        raw["events"].append(self.closing(3, 100000))
        self.assertGreater(self.first(raw)["reserved_cash"], 10000)

    def test_projected_sale_caps_appreciation_at_the_booked_value(self):
        raw = self.raw()
        raw["meta"].update(start="2026-12", end_year=2027, scenario="stochastic")
        raw["meta"]["ontario_retirement_tax"]["settlement_dates"][2027] = "2028-04-30"
        home = raw["people"][0]["housing"][0]
        home.update(purchase_price=500000, current_value=500000, value_growth_pct="economy")
        home.pop("mortgage")
        raw["events"] = [self.sale(2), self.closing(2, 550000)]
        for event in raw["events"]:
            event["at"]["year"] = 2027
        self.assertEqual(self.first(raw)["reserved_cash"], 50000)

    def test_extra_down_payment_does_not_spend_unavailable_sale_cash(self):
        raw = self.raw()
        raw["people"][0]["housing"] = []
        closing = self.closing(2, 60000)
        closing["cash_funding"]["extra_down_payment"] = 100000
        raw["events"] = [closing]
        self.assertEqual(self.first(raw)["reserved_cash"], 60000)

    def test_replacement_cost_protects_cash_needed_for_ordinary_bills(self):
        raw = self.raw()
        person = raw["people"][0]
        person["housing"] = []
        person["spending"]["amount_annual"] = 12000
        person["accounts"][0]["balance"] = 14000
        next(a for a in person["accounts"] if a["id"] == "tfsa").update(balance=20000, growth_pct=8)
        self.add_monthly_bridge(raw, principal=10000, rate=5)
        for order in ("after_tax_cost", ["bridge"]):
            with self.subTest(order=order):
                person["cash_allocation"].update(order=order, targets=[{"id": "bridge"}])
                built = build(raw)
                built.model.step()
                self.assertGreater(built.items["bank"].balance, 11000)
                self.assertLess(built.items["bank"].balance, 13000)

    def test_forecasts_first_pension_payment_at_the_commencement_age(self):
        from ..account.pension import Pension

        raw = self.raw()
        raw["people"][0]["housing"] = []
        self.rrsp(raw, amount=10000, month=3)
        built = build(raw)
        owner = built.people["alex"]
        Pension(owner, company="Example", vesting_years=0, benefit_annual=12000, start_age=40.125)
        built.model.step()
        # First payment is in March, before the dated contribution.
        self.assertEqual(allocations(built)[0].details["liquidity_reserve"], 9000)

    def test_liquid_assets_cover_regular_bills_after_the_last_bank_only_bill(self):
        raw = self.raw()
        person = raw["people"][0]
        person["housing"] = []
        person["spending"]["amount_annual"] = 12000
        next(a for a in person["accounts"] if a["id"] == "tfsa").update(balance=10000, growth_pct=0)
        raw["events"] = [
            {
                "action": "one_time_expense",
                "person": "alex",
                "amount": 2000,
                "at": {"year": 2026, "month": 5, "day": 1},
            }
        ]
        self.rrsp(raw, month=3)
        self.assertEqual(self.first(raw)["liquidity_reserve"], 31000)
        built = build(raw)
        built.people["alex"].withdrawal_floors["tax_free"] = 10000
        built.model.step()
        self.assertEqual(allocations(built)[0].details["liquidity_reserve"], 36000)

    def test_second_target_sees_payoff_in_forecast(self):
        raw = self.raw()
        person = raw["people"][0]
        person["housing"][0]["mortgage"].pop("prepayment_privilege")
        person["accounts"][0]["balance"] = 200000
        person["cash_allocation"].update(order=["home", "invest"], targets=[{"id": "home"}, {"id": "invest"}])
        self.rrsp(raw, month=5)
        built = build(raw)
        built.model.step()
        self.assertEqual(built.items["home"].mortgage.principal, 0)
        self.assertEqual(built.items["bank"].balance, 30000)
        event = allocations(built)[0]
        self.assertLessEqual(event.amount, event.details["surplus"])
        assert_conservation(built.model, monthly=True)

    def test_bridge_payment_in_buffer_and_forecast(self):
        raw = self.raw(buffer_months=2)
        raw["people"][0]["debts"] = [
            {
                "kind": "bridge_line",
                "id": "bridge",
                "credit_limit": 200000,
                "rate_pct": 6,
                "drawn_principal": 200000,
                "interest_mode": "monthly_interest",
                "accrued_through": "2026-01-01",
            }
        ]
        self.rrsp(raw, amount=10000, month=5)
        details = self.first(raw)
        self.assertAlmostEqual(details["buffer"], 4038.36)
        self.assertAlmostEqual(details["liquidity_reserve"], 15926.03)

    def test_earmark_and_earlier_dated_bill_are_additive(self):
        raw = self.raw(reserves=[{"until": "2026-06-01", "amount": 100000}])
        raw["people"][0]["spending"]["amount_annual"] = 24000
        self.rrsp(raw)
        self.assertEqual(self.first(raw)["reserved_cash"], 142000)

    def test_earmarks_are_spent_at_each_deadline(self):
        raw = self.raw(reserves=[{"until": "2026-03-01", "amount": 10000}, {"until": "2026-06-01", "amount": 20000}])
        raw["people"][0]["spending"]["amount_annual"] = 12000
        self.assertEqual(self.first(raw)["reserved_cash"], 38000)

    def test_policy_rrsp_reserve_is_deduplicated_by_deduction_year(self):
        raw = self.raw(reserve_rrsp_fraction="1", reserves=[{"until": "2026-06-01", "amount": 100000}])
        raw["people"][0]["spending"]["amount_annual"] = 24000
        self.rrsp(raw)
        self.assertEqual(self.first(raw)["reserved_cash"], 142000)

    def test_unsettled_ontario_payable_anchors_regular_deficits(self):
        raw = self.raw(reserve_ontario_tax=True)
        raw["meta"].update(start="2026-12", end_year=2027)
        raw["meta"]["ontario_retirement_tax"]["settlement_dates"][2027] = "2028-04-30"
        raw["people"][0]["tfsa_room"]["annual_limits"][2027] = 7000
        raw["people"][0]["spending"]["amount_annual"] = 24000
        raw["events"] = [
            {
                "id": "interest",
                "person": "alex",
                "action": "ontario_tax_statement",
                "taxable_interest": 80000,
                "at": {"year": 2026, "month": 12, "day": 1},
            }
        ]
        self.assertEqual(self.first(raw)["liquidity_reserve"], 9000)

    def test_refund_is_not_an_anchor(self):
        raw = self.raw()
        raw["meta"]["ontario_retirement_tax"]["opening_balances"] = {
            2025: {"balance": -100, "settles_on": "2026-04-30"},
        }
        raw["people"][0]["spending"]["amount_annual"] = 24000
        self.assertEqual(self.first(raw)["liquidity_reserve"], 0)

    def test_no_estimate_when_liquidity_uses_all_cash(self):
        raw = self.raw(reserve_ontario_tax=True)
        raw["people"][0]["cash_allocation"]["order"] = "after_tax_cost"
        raw["events"] = [
            {
                "action": "one_time_expense",
                "person": "alex",
                "amount": 200000,
                "at": {"year": 2026, "month": 2, "day": 1},
            }
        ]
        built = build(raw)
        with patch.object(built.model.income_tax_policy, "allocation_draft_return") as draft:
            built.model.step()
        draft.assert_not_called()
        self.assertFalse(built.model._cash_allocation_runner.marginal_rates)

    def test_ytd_salary_statement_does_not_scale_booked_interest_as_ytd(self):
        raw = self.raw()
        raw["meta"]["start"] = "2026-10"
        owner = raw["people"][0]
        owner["accounts"][0].update(balance=2_000_000, interest_pct=4)
        owner["cash_allocation"]["order"] = "after_tax_cost"
        base = self.first(raw)["marginal_rate"]
        raw["events"] = [
            {
                "id": "salary",
                "person": "alex",
                "action": "ontario_tax_statement",
                "employment": {"salary": 100, "base_cpp": 0, "enhanced_cpp": 0, "ei": 0, "withheld": 0},
                "at": {"year": 2026, "month": 10, "day": 1},
            }
        ]
        self.assertAlmostEqual(self.first(raw)["marginal_rate"], base, delta=0.01)

    def test_schedule_forecasts_retirement_and_job_changes(self):
        options = (
            ({"action": "retire"}, 16000),
            ({"action": "change_job", "job": "job", "salary_annual": 12000}, 16000),
            (
                {
                    "action": "change_job",
                    "job": "job",
                    "stop": True,
                    "new_job": {"id": "new", "company": "Example", "salary_annual": 12000},
                },
                13000,
            ),
        )
        for change, expected in options:
            with self.subTest(change=change):
                raw = without_tfsa(self.raw())
                del raw["meta"]["ontario_retirement_tax"]
                person = raw["people"][0]
                person["spending"]["amount_annual"] = 24000
                person["jobs"] = [{"id": "job", "company": "Example", "salary_annual": 36000}]
                raw["events"] = [
                    {"person": "alex", "at": {"year": 2026, "month": 3, "day": 1}, **change},
                    {
                        "action": "one_time_expense",
                        "person": "alex",
                        "amount": 10000,
                        "at": {"year": 2026, "month": 5, "day": 1},
                    },
                ]
                self.assertEqual(self.first(raw)["liquidity_reserve"], expected)

    def test_cash_payoff_and_repayment_are_forecast(self):
        raw = self.raw()
        raw["people"][0]["debts"] = [
            {
                "kind": "bridge_line",
                "id": "bridge",
                "credit_limit": 50000,
                "rate_pct": 0,
                "drawn_principal": 20000,
                "accrued_through": "2026-01-01",
            }
        ]
        raw["events"] = [
            {
                "action": "repay_bridge",
                "person": "alex",
                "bridge": "bridge",
                "amount": 15000,
                "at": {"year": 2026, "month": 2, "day": 1},
            },
            {
                "action": "pay_mortgage_at_maturity",
                "person": "alex",
                "home": "home",
                "interest_due": 500,
                "at": {"year": 2026, "month": 3, "day": 1},
            },
        ]
        self.assertEqual(self.first(raw)["liquidity_reserve"], 134500)

    def test_month_bucket_reflects_queue_changes(self):
        built = build(self.raw())
        schedule = built.life_events
        self.assertEqual(schedule.events_in_month(2026, 2), ())
        event = LifeEvent(2026, "Expense", built.people["alex"].spending.add_expense, 500, month=2)
        schedule.add(event)
        self.assertEqual(schedule.events_in_month(2026, 2), (event,))
        built.model.step()
        self.assertEqual(allocations(built)[0].details["liquidity_reserve"], 1500)
        built.model.step()
        self.assertEqual(schedule.events_in_month(2026, 2), ())

    def test_option_fx_and_reserve_cash_use_the_same_timeline(self):
        from .test_foreign_cash import foreign_account, fx_event
        from .test_private_option_exercise import option_scenario

        raw = option_scenario()
        raw["people"][0]["accounts"] += [
            foreign_account(),
            {"kind": "brokerage", "id": "invest", "balance": 0, "growth_pct": 0},
        ]
        raw["people"][0]["cash_allocation"] = {
            "order": ["invest"],
            "targets": [{"id": "invest"}],
            "liquidity": {"lookahead_months": 12},
        }
        raw["events"] = [
            raw["events"][1],
            fx_event(2027, 1, 9, "1.4", direction="buy_foreign", units=1000),
            {
                "action": "reserve_cash",
                "person": "owner",
                "bank": "bank",
                "amount": 3000,
                "at": {"year": 2027, "month": 2, "day": 1},
                "release_on": "2027-03-01",
            },
        ]
        self.assertEqual(self.first(raw)["liquidity_reserve"], 10100)

    def test_forecast_applies_scheduled_purchase_and_renewal_terms(self):
        raw = self.raw()
        raw["people"][0]["housing"] = []
        raw["events"] = [
            {
                "action": "buy_home",
                "person": "alex",
                "at": {"year": 2026, "month": 2, "day": 1},
                "home": {
                    "id": "home",
                    "kind": "home",
                    "purchase_price": 121000,
                    "down_payment": 1000,
                    "pmi": False,
                    "closing_cost_pct": 0,
                    "expenses": {"hoa_monthly": 100},
                    "mortgage": {"original_amount": 120000, "term_months": 120, "rate_pct": 0},
                },
            },
            {
                "action": "renew_mortgage",
                "person": "alex",
                "home": "home",
                "rate_pct": 0,
                "at": {"year": 2026, "month": 3, "day": 1},
                "amortization_months": 70,
            },
        ]
        self.rrsp(raw, amount=10000, month=4)
        self.assertEqual(self.first(raw)["liquidity_reserve"], 12900)

    def test_ytd_interest_combines_the_reported_and_simulated_stream(self):
        raw = self.raw()
        raw["meta"]["start"] = "2026-10"
        owner = raw["people"][0]
        owner["accounts"][0].update(balance=2_000_000, interest_pct=4)
        owner["cash_allocation"]["order"] = "after_tax_cost"
        raw["events"] = [
            {
                "id": "opening-interest",
                "person": "alex",
                "action": "ontario_tax_statement",
                "taxable_interest": 60000,
                "at": {"year": 2026, "month": 10, "day": 1},
            }
        ]
        self.assertAlmostEqual(self.first(raw)["marginal_rate"], 0.2965, delta=0.001)

    def add_monthly_bridge(self, raw, *, limit=200000, principal=200000, rate=6, start_month=1):
        raw["people"][0]["debts"] = [
            {
                "kind": "bridge_line",
                "id": "bridge",
                "credit_limit": limit,
                "rate_pct": rate,
                "drawn_principal": principal,
                "interest_mode": "monthly_interest",
                "accrued_through": f"2026-{start_month:02d}-01" if principal else None,
            }
        ]

    def test_forecast_after_february_covers_actual_bridge_bills(self):
        raw = self.raw()
        raw["meta"]["start"] = "2026-02"
        self.add_monthly_bridge(raw, start_month=2)
        self.rrsp(raw, amount=10000, month=5)
        built = build(raw)
        for _ in range(4):
            built.model.step()
        self.assertAlmostEqual(allocations(built)[0].details["liquidity_reserve"], 14005.48)
        self.assertEqual(built.items["rrsp"].balance, 10000)

    def test_bridge_maturity_preserves_cash_for_later_contribution(self):
        raw = self.raw()
        raw["people"][0]["accounts"][0]["balance"] = 160000
        self.add_monthly_bridge(raw, principal=0, rate=0)
        raw["events"] = [
            {
                "action": "pay_mortgage_at_maturity",
                "person": "alex",
                "home": "home",
                "bridge": "bridge",
                "interest_due": 0,
                "cash_floor": 10000,
                "at": {"year": 2026, "month": 2, "day": 1},
            }
        ]
        self.rrsp(raw, month=3)
        built = build(raw)
        for _ in range(3):
            built.model.step()
        self.assertAlmostEqual(allocations(built)[0].details["liquidity_reserve"], 149000)
        self.assertEqual(built.items["rrsp"].balance, 30000)

    def test_shared_bridge_credit_is_available_only_once(self):
        from ..housing.home import MortgagePayoffShortfall

        raw = self.raw()
        raw["people"][0]["accounts"][0]["balance"] = 200000
        self.add_monthly_bridge(raw, limit=80000, principal=0, rate=0)
        raw["events"] = [
            {
                "action": "pay_mortgage_at_maturity",
                "person": "alex",
                "home": "home",
                "bridge": "bridge",
                "replace_with": "bridge",
                "replace_principal": 60000,
                "replace_eligible_fraction": 0,
                "interest_due": 0,
                "at": {"year": 2026, "month": 2, "day": 1},
            }
        ]
        built = build(raw)
        built.model.step()
        self.assertEqual(allocations(built)[0].details["liquidity_reserve"], 39000)
        built.model.step()
        self.assertEqual(built.people["alex"].debt, 0)
        self.assertEqual(built.items["bridge"].drawn_principal, 80000)

        del raw["people"][0]["cash_allocation"]
        raw["people"][0]["accounts"][0]["balance"] = 1000
        built = build(raw)
        built.model.step()
        with self.assertRaises(MortgagePayoffShortfall):
            built.model.step()
        self.assertEqual(built.items["bridge"].drawn_principal, 0)

    def test_monthly_bridge_payoff_counts_only_unbilled_interest(self):
        raw = self.raw()
        raw["people"][0]["housing"] = []
        self.add_monthly_bridge(raw, principal=100000, rate=12)
        raw["events"] = [
            {
                "action": "repay_bridge",
                "person": "alex",
                "bridge": "bridge",
                "at": {"year": 2026, "month": 7, "day": 1},
            }
        ]
        self.assertAlmostEqual(self.first(raw)["liquidity_reserve"], 104931.51)
        raw["events"][0]["at"]["day"] = 15
        self.assertAlmostEqual(self.first(raw)["liquidity_reserve"], 105391.78)

    def test_rescheduling_uses_month_buckets_with_liquidity_off(self):
        raw = self.raw()
        del raw["people"][0]["cash_allocation"]["liquidity"]
        built = build(raw)
        schedule = built.life_events
        fired = []
        event = LifeEvent(2026, "Reschedule", fired.append, "rescheduled", month=2)
        schedule.add(event)
        snapshot = schedule.events_in_month(2026, 2)
        event.set_date(3, 1)
        self.assertEqual(snapshot, (event,))
        self.assertEqual(schedule.events_in_month(2026, 2), ())
        for _ in range(2):
            built.model.step()
        self.assertEqual(fired, [])
        built.model.step()
        self.assertEqual(fired, ["rescheduled"])
        self.assertNotIn(event, schedule.life_events)
