# Copyright 2026 Spencer Williams
#
# Use of this source code is governed by an MIT license:
# https://github.com/sw23/life-model/blob/main/LICENSE

"""Spending categories and the age schedule together with bank-sourced contribution plans and the savings sweep.

A contribution is made after the month's bills, so it is never funded by money the month's spending
(categories included) needs; nothing is sold to pay a bill a contribution emptied the bank for; net worth
covers statement-entered assets and liabilities (a home, a HELOC, a policy's cash value and loan, a CD)."""

import unittest
from pathlib import Path

from ..account.bank import BankAccount
from ..account.brokerage import BrokerageAccount
from ..cash_allocation import CashAllocationPolicy, CashAllocationTarget
from ..config.financial_config import FinancialConfig
from ..debt.heloc import HomeEquityLine
from ..housing.home import Home, HomeExpenses
from ..insurance.life_insurance import LifeInsurance, LifeInsuranceType
from ..ledger import account_label, household_balance_sheet
from ..model import LifeModel
from ..people.family import Family
from ..people.person import Person, Spending, SpendingLine
from ..policies import ContributionPlan
from ..work.job import Job, Salary

TEST_CONFIG = str(Path(__file__).parent / "fixtures" / "test_config.yaml")


def _household(*, categories, schedule=None, birth="1985-01", bank=0.0, end_year=2026, salary=60000):
    model = LifeModel(start_year=2026, end_year=end_year, config=FinancialConfig(config_file=TEST_CONFIG))
    spending = Spending(model, 0, 0, categories=categories, schedule=schedule)
    person = Person(Family(model), "P", None, 70, spending, birth=birth)
    bank = BankAccount(person, company="Bank", balance=bank, interest_pct=0)
    Job(person, company="Co", role="R", salary=Salary(model, base_annual=salary))
    brokerage = BrokerageAccount(person, company="Broker", growth_pct=0)
    return model, person, bank, brokerage


def _tax_month(**household) -> float:
    """A twelfth of the year's taxes on this steady pay (the contribution plan's monthly hold-back), from the
    same household's year without the plan."""
    model, *_ = _household(**household)
    model.step_year()
    return model.tax_returns[2026].total_tax / 12


def spending_paid(person) -> float:
    return person.spending.get_yearly_spending()


class TestContributionsAfterSpendingCategories(unittest.TestCase):
    def _eleven_months(self, model, brokerage):
        """Run January through November and return the contributions by month and the events so far."""
        for _ in range(11):
            model.step()
        ledger = model.ledger.to_frame()
        label = account_label(brokerage)
        rows = ledger[(ledger.to_account == label) & (ledger.cause == "contribution plan")]
        return rows.groupby("month").amount.sum().to_dict(), set(model.event_log.to_frame()["kind"])

    def test_contribution_takes_only_what_the_months_categories_leave(self):
        categories = {
            "groceries": SpendingLine(1500, period="monthly", growth_pct=0),
            "travel": SpendingLine(30000, growth_pct=0, essential=False),
        }
        # $90,000 of pay: at $60,000 the year's tax, which the plan holds back, would leave nothing to contribute.
        model, person, _bank, brokerage = _household(categories=categories, salary=90000)
        person.add_contribution_plan(ContributionPlan(brokerage, amount_annual=24000))
        by_month, kinds = self._eleven_months(model, brokerage)
        # $7,500 of pay a month, $4,000 of categorized spending: $3,500 left, less the month's share of the year's
        # (unwithheld) tax, which the plan holds back for December; not the plan's $2,000... unless that is less.
        left = 7500.0 - 4000.0 - _tax_month(categories=categories, salary=90000)
        self.assertGreater(left, 0)
        self.assertLess(left, 2000.0)
        for month in range(1, 12):
            self.assertAlmostEqual(by_month.get(month, 0.0), left, places=2)
        self.assertNotIn("forced_sale", kinds)
        self.assertNotIn("shortfall_debt", kinds)
        self.assertEqual(person.debt, 0)
        self.assertAlmostEqual(spending_paid(person), 11 * 4000, places=6)

    def test_schedule_step_frees_cash_for_the_plan(self):
        categories = {"living": SpendingLine(4000, period="monthly", growth_pct=0)}
        # Turns 41 in July 2026: spending halves from July.
        model, person, _bank, brokerage = _household(
            categories=categories, schedule=[(41, 50)], birth="1985-07", salary=90000
        )
        person.add_contribution_plan(ContributionPlan(brokerage, amount_annual=24000))
        by_month, kinds = self._eleven_months(model, brokerage)
        left = 7500.0 - 4000.0 - _tax_month(categories=categories, schedule=[(41, 50)], birth="1985-07", salary=90000)
        for month in range(1, 7):
            self.assertAlmostEqual(by_month.get(month, 0.0), left, places=2)
        # From July $2,000 more is left: the plan catches up toward its yearly $24,000 within it.
        for month in range(7, 12):
            self.assertGreater(by_month.get(month, 0.0), left)
            self.assertLessEqual(by_month.get(month, 0.0), left + 2000.0 + 1e-6)
        self.assertNotIn("forced_sale", kinds)
        self.assertEqual(person.debt, 0)

    def test_sweep_keeps_the_floor_for_next_years_categories(self):
        categories = {"living": SpendingLine(3000, period="monthly", growth_pct=0)}
        model, person, _bank, brokerage = _household(categories=categories, bank=5000, end_year=2027)
        brokerage.spec_id = "brokerage"
        person.cash_allocation = CashAllocationPolicy(
            cash_floor=6000,
            order=["brokerage"],
            reserve_unpaid_tax=False,
            targets=[CashAllocationTarget(id="brokerage", timing="year_end")],
        )
        model.step_year()
        self.assertAlmostEqual(person.bank_account_balance, 6000, places=2)
        self.assertGreater(brokerage.balance, 0)
        result = model.run()
        self.assertNotIn("forced_sale", set(result.events["kind"]))
        self.assertEqual(person.debt, 0)


class TestNetWorthCoversStatementItems(unittest.TestCase):
    def test_every_new_asset_and_liability_is_on_the_balance_sheet(self):
        from ..account.fixed_income import FixedIncomeHolding

        model, person, bank, _brokerage = _household(
            categories={"living": SpendingLine(1000, period="monthly", growth_pct=0)}, bank=50000
        )
        home = Home(person, "House", 400000, 0.0, 0, None, HomeExpenses(model), current_value=450000)
        heloc = HomeEquityLine(person, home=home, credit_limit=50000, rate_pct=8, balance=10000)
        policy = LifeInsurance(person, LifeInsuranceType.WHOLE, 100000, 100, cash_value=9000, loan_balance=2000)
        holding = FixedIncomeHolding(person, kind="cd", face=10000, rate_pct=4.0, maturity="2028-01")
        sheet = household_balance_sheet(model)
        for agent, value in ((home, 450000), (heloc, -10000), (policy, 7000), (holding, 10000), (bank, 50000)):
            self.assertAlmostEqual(sheet.lines[account_label(agent)], value, places=6)
        model.checks = "strict"
        model.run()


if __name__ == "__main__":
    unittest.main()
