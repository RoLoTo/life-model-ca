"""Month-end allocation through the household and direct liability APIs."""

import unittest
from datetime import date
from unittest.mock import patch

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


def build(raw):
    built = build_household(spec_of(raw), config=fixture_config())
    built.model.checks = "strict"
    return built


def allocations(built):
    return built.model.event_log.of_kind(EventKind.CASH_ALLOCATION)


class TestCashAllocation(unittest.TestCase):
    def test_explicit_order_spills_past_privilege_and_tfsa_room(self):
        built = build(inputs(order=["home", "tfsa", "invest"], cash_floor=80000))
        built.model.step()
        self.assertEqual(built.items["home"].mortgage.principal, 109000)
        self.assertEqual(built.items["tfsa"].balance, 1500)
        self.assertEqual(built.items["invest"].balance, 7500)
        self.assertEqual(built.items["bank"].balance, 80000)
        self.assertEqual(built.items["reserve"].balance, 20000)
        self.assertEqual(allocations(built)[0].amount, 19000)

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
        built = build(raw)
        built.model.step()
        self.assertEqual(built.items["tfsa"].balance, 1250)
        self.assertEqual(built.items["invest"].balance, 0)
        targets = allocations(built)[0].details["targets"]
        self.assertEqual([target["id"] for target in targets], ["tfsa", "invest", "bridge", "home"])
        self.assertEqual([target["reason"] for target in targets[2:]], ["below_cash", "below_cash"])

    def test_grace_balance_has_zero_effective_cost(self):
        raw = inputs()
        raw["people"][0]["accounts"][0]["interest_pct"] = 1
        built = build(raw)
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
        built = build(raw)
        built.model.step()
        event = allocations(built)[0]
        self.assertEqual(event.details["surplus"], 85000)
        self.assertEqual(event.details["rrsp_reserve"], 4000)
        self.assertEqual([target["amount"] for target in event.details["targets"]], [8500, 38250, 0])
        self.assertEqual(event.details["targets"][-1]["reason"], "out_of_window")
        built.model.step()
        event = allocations(built)[1]
        self.assertEqual(event.details["dated_reserves"], 0)
        self.assertEqual(event.details["targets"][0]["reason"], "out_of_window")
        self.assertEqual(event.details["targets"][-1]["amount"], 1500)
        built.model.step()
        event = allocations(built)[2]
        self.assertEqual(event.details["targets"][0]["amount"], 1500)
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
        built = build(raw)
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
        built = build(raw)
        policy = spec_from_model(built.model).people[0].cash_allocation
        self.assertEqual(policy, spec_of(raw).people[0].cash_allocation)
        home = built.items["home"]
        payer = built.people["alex"]
        self.assertEqual(home.mortgage.prepay(100, date(2026, 1, 1), payer=payer), 100)
        built.model.step()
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
        self.assertAlmostEqual(event.details["cash_rate_pct"], 2.4)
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
        built = build(raw)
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
