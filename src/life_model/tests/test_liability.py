# Copyright 2026 Spencer Williams
#
# Use of this source code is governed by an MIT license:
# https://github.com/sw23/life-model/blob/main/LICENSE

import unittest
from datetime import date

from ..debt.bridge import DatedBridgeLine
from ..debt.car_loan import CarLoan
from ..debt.credit_card import CreditCard
from ..debt.heloc import HomeEquityLine
from ..debt.liability import Liability
from ..debt.student_loan import StudentLoan, StudentLoanType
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
        self.assertCountEqual(self.owner.liabilities, [card, self.mortgage])
        self.assertTrue(all(isinstance(debt, Liability) for debt in self.owner.liabilities))
