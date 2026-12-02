# Copyright 2026 Spencer Williams
#
# Use of this source code is governed by an MIT license:
# https://github.com/sw23/life-model/blob/main/LICENSE

import unittest
from copy import deepcopy
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from ..canada.rental_property import OntarioRental
from ..checks import account_residuals
from ..debt.bridge import DatedBridgeLine
from ..debt.car_loan import CarLoan
from ..debt.credit_card import CreditCard
from ..debt.heloc import HomeEquityLine
from ..debt.liability import Liability
from ..debt.student_loan import StudentLoan, StudentLoanType
from ..lifeevents import LifeEvent, LifeEvents
from ..model import EventKind
from ..spec import build_household
from .spec_helpers import fixture_config, spec_of
from .test_mortgage_prepayment_caps import capped_inputs


class TestLiability(unittest.TestCase):
    def setUp(self):
        self.built = build_household(spec_of(capped_inputs()), config=fixture_config())
        self.bank = self.built.items["bank"]
        self.home = self.built.items["home"]
        self.owner = self.home.person
        self.mortgage = self.home.mortgage
        self.when = date(2026, 1, 1)

    def test_mortgage_prepayment_uses_privilege_without_advancing_schedule(self):
        debt = self.mortgage
        self.assertEqual(debt.balance, debt.principal)
        self.assertEqual(debt.payoff_amount(self.when), debt.balance)
        self.assertEqual(debt.prepay_capacity(self.when), 10000)
        balance, payments = debt.balance, debt.payments_made
        self.assertEqual(debt.prepay(15000, self.when), 10000)
        self.assertEqual(debt.balance, balance - 10000)
        self.assertEqual(debt.payments_made, payments)
        self.assertEqual(self.bank.balance, 90000)
        self.assertEqual(debt.prepay_capacity(self.when), 0)
        self.assertEqual(debt.prepay_capacity(date(2026, 5, 15)), 12000)

    def test_amortizing_loan_prepayment_reduces_principal_without_accruing_interest(self):
        debt = CarLoan(self.owner, original_amount=2000, term_months=12, rate_pct=6)
        self.assertEqual(debt.rate_pct, 6)
        self.assertEqual(debt.deductible_share, 0)
        self.assertEqual(debt.prepay(500, self.when), 500)
        self.assertEqual(debt.payoff_amount(self.when), 1500)
        self.assertEqual(debt.payments_made, 0)
        self.assertEqual(debt.interest_paid_this_year, 0)
        self.assertEqual(self.bank.balance, 99500)

    def test_card_prepayment_caps_payment_at_balance(self):
        debt = CreditCard(self.owner, name="Card", credit_limit=2000, balance=1000, rate_pct=20)
        self.assertEqual(debt.prepay_capacity(self.when), 1000)
        self.assertEqual(debt.prepay(1500, self.when), 1000)
        self.assertEqual(debt.balance, 0)
        self.assertEqual(debt.interest_paid_this_year, 0)
        self.assertEqual(self.bank.balance, 99000)

    def test_student_loan_prepayment_uses_only_spendable_cash(self):
        debt = StudentLoan(
            self.owner, original_amount=1000, term_months=12, rate_pct=5, loan_type=StudentLoanType.UNKNOWN
        )
        self.bank.withdraw(99700)
        self.assertEqual(debt.prepay(500, self.when), 300)
        self.assertEqual(debt.balance, 700)
        self.assertEqual(debt.payments_made, 0)
        self.assertEqual(self.built.items["reserve"].balance, 20000)

    def test_heloc_prepayment_preserves_improvement_share(self):
        debt = HomeEquityLine(
            self.owner, home=self.home, credit_limit=2000, balance=1000, rate_pct=5, improvement_balance=250
        )
        self.assertEqual(debt.prepay(400, self.when), 400)
        self.assertEqual(debt.balance, 600)
        self.assertEqual(debt.improvement_balance, 150)

    def test_bridge_prepayment_preserves_interest_and_principal_tracing(self):
        debt = DatedBridgeLine(
            self.owner,
            credit_limit=2000,
            rate_pct=7.3,
            drawn_principal=1000,
            accrued_interest=10,
            accrued_through=self.when,
            rental_home=self.home,
            eligible_principal=250,
        )
        self.assertEqual(debt.prepay_capacity(self.when), 1010)
        self.assertEqual(debt.payoff_amount(date(2026, 1, 6)), 1011)
        self.assertEqual(debt.prepay(110, self.when), 110)
        self.assertEqual(debt.balance, 900)
        self.assertEqual(debt.eligible_principal, 225)
        self.assertEqual(debt.stat_interest_payment_history, [10])
        self.assertEqual(self.bank.balance, 99890)

    def test_liabilities_includes_the_mortgage_once(self):
        card = CreditCard(self.owner, name="Card", credit_limit=1000)
        self.assertEqual(self.owner.all_debts, [card])
        self.assertCountEqual(self.owner.liabilities, [card, self.mortgage, self.owner.carried_bills, self.owner.assessed_tax])
        self.assertTrue(all(isinstance(debt, Liability) for debt in self.owner.liabilities))

    def test_common_service_includes_multiple_mortgages_and_other_loans(self):
        inputs = capped_inputs()
        person = inputs["people"][0]
        second = deepcopy(person["housing"][0])
        second.update(id="second-home", name="Second home")
        person["housing"].append(second)
        built = build_household(spec_of(inputs), config=fixture_config())
        owner = built.people["alex"]
        loan = CarLoan(owner, original_amount=2000, term_months=12, rate_pct=6)
        entries = owner.debt_service.service_month_detail()
        self.assertCountEqual(
            [entry[0] for entry in entries], [loan, *(home.mortgage for home in owner.homes)]
        )
        for debt, paid, interest, before, after in entries:
            self.assertEqual(debt.payments_made, 1)
            self.assertAlmostEqual(before - after, paid - interest, places=2)

    def test_dated_bridge_prepayment_accrues_through_payment_date(self):
        debt = DatedBridgeLine(
            self.owner,
            credit_limit=2000,
            rate_pct=7.3,
            drawn_principal=1000,
            accrued_interest=10.006,
            accrued_through=self.when,
        )
        when = date(2026, 1, 20)
        self.assertEqual(debt.payoff_amount(when), 1013.81)
        self.assertEqual(debt.prepay_capacity(when), 1013.81)
        self.assertEqual(debt.accrued_through, self.when)
        self.assertEqual(debt.prepay(2000, when), 1013.81)
        self.assertEqual(debt.balance, 0)
        self.assertEqual(debt.interest_paid_this_year, 3.8)
        self.assertEqual(debt.stat_interest_payment_history, [13.81])

    def test_card_prepayment_rounds_down_and_preserves_grace_for_unbilled_charges(self):
        debt = CreditCard(self.owner, name="Card", credit_limit=2000, balance=100, rate_pct=12)
        self.assertTrue(debt.charge(50, grace=True))
        self.assertEqual(debt.prepay(Decimal("1.234"), self.when), 1.23)
        self.assertAlmostEqual(debt.get_interest_amount(), 0.9877)
        self.assertEqual(debt.prepay(100, self.when), 100)
        self.assertEqual(debt.get_interest_amount(), 0)
        self.assertEqual(debt.rate_pct, 12)

    def test_month_end_bridge_event_reports_partial_interest_payment(self):
        inputs = capped_inputs()
        inputs["people"][0]["debts"] = [
            {
                "kind": "bridge_line",
                "id": "bridge",
                "credit_limit": 2000,
                "rate_pct": 0,
                "drawn_principal": 1000,
                "accrued_interest": 10.006,
                "accrued_through": "2026-01-01",
            }
        ]
        inputs["events"] = [
            {
                "action": "prepay_bridge",
                "person": "alex",
                "bridge": "bridge",
                "cash_floor": 98995.75,
                "at": {"year": 2026, "month": 1, "day": 31},
            }
        ]
        built = build_household(spec_of(inputs), config=fixture_config())
        debt = built.items["bridge"]
        model = built.model
        model.checks = "strict"
        model.step()
        (event,) = model.event_log.of_kind(EventKind.BRIDGE_PREPAYMENT)
        self.assertEqual(event.details["interest_paid"], 4.25)
        self.assertEqual(event.details["principal_paid"], 0)
        self.assertEqual(debt.balance, 1005.76)
        self.assertEqual(debt.accrued_through, date(2026, 2, 1))

    def test_liabilities_after_sale(self):
        self.home.sell(selling_cost_percent=0)
        self.assertCountEqual(self.owner.liabilities, [self.owner.carried_bills, self.owner.assessed_tax])

    def _married_household(self):
        inputs = capped_inputs()
        spouse = deepcopy(inputs["people"][0])
        spouse.update(id="sam", name="Sam", accounts=[{"kind": "bank", "id": "sam_bank", "balance": 0}], housing=[])
        inputs["people"].append(spouse)
        inputs["relationships"] = {"marriages": [{"spouses": ["alex", "sam"], "year": 2020}]}
        return build_household(spec_of(inputs), config=fixture_config())

    def test_liabilities_for_spouse_and_after_inheritance(self):
        built = self._married_household()
        owner, spouse = (built.people[name] for name in ("alex", "sam"))
        mortgage = built.items["home"].mortgage
        card = CreditCard(owner, name="Card", credit_limit=1000, balance=100)
        self.assertCountEqual(owner.liabilities, [mortgage, card, owner.carried_bills, owner.assessed_tax])
        self.assertCountEqual(spouse.liabilities, [spouse.carried_bills, spouse.assessed_tax])
        owner.die()
        self.assertEqual(owner.liabilities, [])
        self.assertCountEqual(spouse.liabilities, [mortgage, card, spouse.carried_bills, spouse.assessed_tax])
        self.assertIs(mortgage.person, spouse)

    def test_deductible_share_of_us_mortgage(self):
        self.mortgage.acquisition_cap = self.mortgage.balance / 2
        self.assertEqual(self.mortgage.deductible_share, 0.5)

    def test_deductible_share_of_ontario_mortgage_and_bridge(self):
        self.built.model.income_tax_policy = SimpleNamespace(owner=self.owner)
        self.assertEqual(self.mortgage.deductible_share, 0)
        self.home.ontario_rental = OntarioRental(self.when, Decimal(0), Decimal(0), Decimal("0.75"))
        self.assertEqual(self.mortgage.deductible_share, 0.75)
        debt = DatedBridgeLine(
            self.owner,
            credit_limit=2000,
            rate_pct=5,
            drawn_principal=1000,
            accrued_through=self.when,
            rental_home=self.home,
            eligible_principal=250,
        )
        self.assertEqual(debt.deductible_share, 0.25)

    def test_spouse_held_rental_debts_have_no_deductible_share(self):
        built = self._married_household()
        home = built.items["home"]
        built.model.income_tax_policy = SimpleNamespace(owner=built.people["sam"])
        home.ontario_rental = OntarioRental(self.when, Decimal(0), Decimal(0), Decimal(1))
        debt = DatedBridgeLine(
            home.person,
            credit_limit=2000,
            rate_pct=5,
            drawn_principal=1000,
            accrued_through=self.when,
            rental_home=home,
            eligible_principal=250,
        )
        self.assertEqual(home.mortgage.deductible_share, 0)
        self.assertEqual(debt.deductible_share, 0)

    def test_prepayments_conserve_cash_for_each_liability(self):
        owner = self.owner
        CarLoan(owner, original_amount=2000, term_months=12, rate_pct=6)
        StudentLoan(owner, loan_type=StudentLoanType.UNKNOWN, original_amount=2000, term_months=12, rate_pct=6)
        CreditCard(owner, name="Card", credit_limit=2000, balance=1000, rate_pct=12)
        HomeEquityLine(owner, home=self.home, credit_limit=2000, balance=1000, rate_pct=5)
        DatedBridgeLine(owner, credit_limit=2000, rate_pct=7.3, drawn_principal=1000, accrued_through=self.when)

        def prepay():
            for debt in owner.liabilities:
                if not debt.allocation_timings:
                    self.assertEqual(debt.prepay(100, date(2026, 1, 20)), 0)
                    continue
                with self.subTest(debt=type(debt).__name__):
                    self.assertEqual(debt.prepay(100, date(2026, 1, 20)), 100)

        model = self.built.model
        LifeEvents(model, [LifeEvent(2026, "Prepay debts", prepay, month=1, day=20)])
        model.checks = "strict"
        model.step()
        self.assertEqual(account_residuals(model, 2026, month=1), {})
