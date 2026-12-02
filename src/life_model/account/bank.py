# Copyright 2022 Spencer Williams
#
# Use of this source code is governed by an MIT license:
# https://github.com/sw23/life-model/blob/main/LICENSE

import html
from datetime import date
from decimal import ROUND_DOWN, Decimal
from typing import ClassVar

from ..base_classes import FinancialAccount
from ..cash_funding import FundingQuote
from ..deprecated_names import deprecated_arguments
from ..economy import annual_to_monthly
from ..ledger import FlowKind
from ..model import compound_interest, snap_money
from ..people.person import Person
from ..tax.income import IncomeType

#: ``compounding`` choices and the number of compounding periods per year each means.
COMPOUNDING_PERIODS = {"monthly": 12, "annual": 1}


class BankFundingShortfall(ValueError):
    """An exact dated payment needs more of the owner's settled CAD."""

    def __init__(self, bank, on, amount):
        self.on = on
        self.amount = amount
        self.currency = "CAD"
        self.person_id = getattr(bank.owner, "spec_id", None)
        super().__init__(f"{on.isoformat()}: CAD {amount:,.2f} in additional settled bank cash is required")


def fund_from_owned_banks(bank, amount: Decimal, *, on: date):
    """Consolidate whole cents from one owner's settled non-reserve bank accounts."""

    def available(account):
        return max(Decimal(0), Decimal(str(snap_money(account.balance))).quantize(Decimal(".01"), rounding=ROUND_DOWN))

    gap = amount - available(bank)
    if gap <= 0:
        return
    others = [
        (candidate, available(candidate))
        for candidate in bank.owner.usable_bank_accounts
        if candidate is not bank and candidate.owner is bank.owner and not candidate.reserve
    ]
    total = sum((cash for _, cash in others), Decimal(0))
    if total < gap:
        raise BankFundingShortfall(bank, on, gap - total)
    for candidate, cash in others:
        moved = min(gap, cash)
        if moved:
            amount_moved = float(moved)
            candidate.withdraw(amount_moved)
            bank.deposit(amount_moved)
            bank.model.ledger.post(
                amount_moved,
                FlowKind.TRANSFER,
                from_account=candidate,
                to_account=bank,
                cause="Fund dated payment from owner's bank balances",
            )
            gap -= moved
        if not gap:
            break


class BankAccount(FinancialAccount):
    """A cash account (checking/savings) paying interest.

    ``interest_rate`` is a nominal annual rate (APR, percent) compounded ``compounding`` times a
    year, so the effective yield (APY) is ``(1 + APR / n) ** n - 1``: a 5% APR compounded monthly
    yields 5.116%; pass ``compounding="annual"`` when the rate you have is an APY.

    Interest accrues monthly in the ``step`` stage before the month's bills are paid (priority -10,
    like investment growth): ``APR / 12`` a month when compounded monthly, ``(1 + APY)^(1/12) - 1``
    when the rate is an annual-compounding APY. It is posted to the owner's income ledger as ordinary
    :attr:`~life_model.tax.income.IncomeType.INTEREST` income (net investment income for the §1411
    surtax), so it is taxed with the year's return. Year-end statistics are taken in
    ``collect_stats``.
    """

    STATS_OWNED = frozenset({"stat_useable_balance"})

    # Accrue interest before tax-unit settlement (0) so the interest is on this year's return.
    STEP_PRIORITY: ClassVar[dict[str, int]] = {"step": -10}

    @deprecated_arguments({"interest_rate": "interest_pct"}, positional=("company", "type", "balance", "interest_pct"))
    def __init__(
        self,
        owner: Person,
        *,
        company: str = "Bank",
        type: str = "Bank",
        balance: float = 0,
        interest_pct: float | None = None,
        compounding: str | None = None,
        reserve: bool = False,
        joint_owner: Person | None = None,
        joint_primary: bool = False,
    ):
        """Class modeling bank accounts

        Args:
            owner (Person): Person that owns the Bank Account.
            company (str): Company at which the bank account belongs.
            type (str, optional): Type of account. Defaults to 'Bank'.
            balance (float, optional): Balance of account. Defaults to 0.
            interest_pct (float, optional): Nominal annual interest rate (APR, percent); deprecated
                alias ``interest_rate``. Defers to the economy's cash yield each year if None.
            compounding (str, optional): ``"monthly"`` or ``"annual"`` compounding of
                ``interest_pct``. Defaults to the configured ``accounts.bank.compound_rate`` (monthly).
            reserve (bool, optional): An emergency reserve: income is not deposited here
                and the household waterfall draws it only after every other source (the ``reserve``
                step). Defaults to False.
            joint_owner (Person, optional): The spouse who owns the account jointly with ``owner``. Either
                spouse's income can be paid in (the joint owner's lands here when they have no spending bank
                account of their own, or when ``joint_primary``), the joint owner can pay from it, its interest
                is split half and half between their returns, and it passes to the survivor at a death,
                outside the estate. It stays registered under ``owner``.
            joint_primary (bool, optional): The joint owner's income is paid here even when they have bank
                accounts of their own.

        Every argument after ``owner`` is keyword-only (positional use is deprecated).
        """
        interest_rate = interest_pct
        super().__init__(owner, balance)
        self.company = company
        self.type = type
        #: Whether this is an emergency reserve (drawn last by the waterfall, never receives income).
        self.reserve = reserve
        self.joint_owner = joint_owner
        self.joint_primary = joint_primary
        bank_config = self.model.config.accounts.bank
        # An explicit interest_rate overrides the economy; None defers to the
        # economy's cash yield, re-read each year.
        self._interest_rate_override = interest_rate
        if compounding is None:
            self.compound_rate = bank_config.compound_rate
        elif compounding in COMPOUNDING_PERIODS:
            self.compound_rate = COMPOUNDING_PERIODS[compounding]
        else:
            raise ValueError(f"Unknown compounding {compounding!r}; expected one of {list(COMPOUNDING_PERIODS)}")

        self.stat_total_interest = 0
        self.stat_useable_balance = 0

        # Register with the model registry
        self.model.registries.bank_accounts.register(owner, self)

    @property
    def interest_rate(self) -> float:
        """Annual interest rate (APR, percent): the explicit override if set, else the economy's yield."""
        if self._interest_rate_override is not None:
            return self._interest_rate_override
        return self.model.economy.cash_yield(self.model.year)

    @property
    def expected_annual_yield_pct(self) -> float:
        """Expected APY using the account's compounding convention."""
        rate = self._interest_rate_override
        if rate is None:
            rate = self.model.economy.expected_rate("cash_yield")
        return rate if self.compound_rate == 1 else compound_interest(100, rate, self.compound_rate)

    @interest_rate.setter
    def interest_rate(self, value: float | None) -> None:
        self._interest_rate_override = value

    @property
    def draw_source(self) -> str | None:
        return "reserve" if self.reserve and self is not self.owner.primary_bank_account else None

    draw_kind = FlowKind.TRANSFER
    draw_cause = "reserve draw"
    allocation_timings = ("year_end",)

    def allocation_rate(self, marginal_rate: float, taxable_fraction: float) -> float:
        return self.expected_annual_yield_pct * (1 - marginal_rate)

    def funding_quotes(self, when, rates):
        source = "reserve" if self.reserve else "bank"
        return (FundingQuote(source, self.balance, self.expected_annual_yield_pct * (1 - rates.ordinary)),)

    def _repr_html_(self):
        return f"{self.type} account at {html.escape(self.company)} balance: ${self.balance:,}"

    @property
    def monthly_interest_rate(self) -> float:
        """This month's interest rate (percent): a twelfth of the APR when compounded monthly, else the
        monthly equivalent of the annual rate."""
        if self.compound_rate == 12:
            return self.interest_rate / 12
        return annual_to_monthly(compound_interest(100, self.interest_rate, self.compound_rate))

    def step(self):
        # Apply this month's interest and record it as ordinary income for the year's return.
        interest = self.balance * self.monthly_interest_rate / 100
        self.balance += interest
        self.stat_total_interest += interest
        self.model.ledger.post(interest, FlowKind.INTEREST, to_account=self, source=self.company, agent=self.person)
        if interest != 0:
            self.add_income(IncomeType.INTEREST, interest, source="bank_interest")

    def collect_stats(self):
        # Year-end statistics, after the month's bills and the year's taxes were paid.
        self.stat_useable_balance = self.balance
