# Copyright 2025 Spencer Williams
#
# Use of this source code is governed by an MIT license:
# https://github.com/sw23/life-model/blob/main/LICENSE

from ..base_classes import Investment
from ..cash_funding import WithdrawalBucket
from ..ledger import FlowKind
from ..model import Event, EventKind
from ..people.person import Person
from ..tax.income import IncomeType


class InheritedPretaxAccount(Investment):
    """A non-spouse beneficiary's inherited pre-tax retirement balance under the SECURE Act 10-year rule.

    When a non-spouse inherits a decedent's pre-tax retirement money (traditional 401k / IRA), the
    balance moves into this account rather than into the beneficiary's income as a single-year lump
    sum. The account keeps growing like any equity
    :class:`~life_model.base_classes.Investment`, and each year distributes an even slice —
    ``balance / years_remaining`` — over ten years, recording each distribution as
    :class:`~life_model.tax.income.IncomeType.PRETAX_DISTRIBUTION` (ordinary income, no FICA) and
    depositing the cash. Because growth continues, the ten distributions sum to more than the
    starting balance; the tax is spread and deferred instead of stacked into the death year.

    Simplifications:
      * Even-spread strategy only (equal fractional withdrawals); real beneficiaries may bunch or
        defer distributions within the ten-year window to manage brackets.
      * No separate RMD-continuation rule for eligible designated beneficiaries; every non-spouse
        heir uses the flat ten-year spread.
    """

    STATS_OWNED = frozenset({"stat_useable_balance", "stat_inherited_ira_balance"})
    BALANCE_STAT = "stat_inherited_ira_balance"

    def __init__(self, beneficiary: Person, balance: float, decedent_name: str, years: int = 10):
        """Create an inherited pre-tax account for a non-spouse beneficiary.

        Args:
            beneficiary: The person who inherited the pre-tax balance.
            balance: The inherited pre-tax balance.
            decedent_name: Name of the decedent (for event logging).
            years: Number of years over which to distribute the balance (SECURE Act: 10).
        """
        super().__init__(beneficiary, balance, asset_class="equity")
        self.decedent_name = decedent_name
        self.years_remaining = years

    def get_balance(self) -> float:
        return self.balance

    def deposit(self, amount: float) -> bool:
        # Inherited accounts do not accept new contributions.
        return False

    def withdraw(self, amount: float) -> float:
        if amount <= 0:
            return 0.0
        actual = min(amount, self.balance)
        self.balance -= actual
        return actual

    def distribute(self, amount: float) -> float:
        paid = self.withdraw(amount)
        self.person.income.add(IncomeType.PRETAX_DISTRIBUTION, paid, source="inherited")
        return paid

    def withdrawal_buckets(self, source: str):
        if source != "pretax":
            return ()
        return (WithdrawalBucket(
            4, self.balance, self.distribute, "inherited IRA withdrawal", 1.0,
        ),)

    def funding_quotes(self, when, rates):
        return tuple(bucket.quote("pretax", self.expected_growth_rate, rates)
                     for bucket in self.withdrawal_buckets("pretax"))

    def collect_stats(self):
        """Surface the remaining corpus in the useable-balance stat so the inherited money is visible
        to balance reporting during the 10-year window. Inherited-account withdrawals carry no
        early-withdrawal penalty (death exception), so the full balance is genuinely useable."""
        super().collect_stats()
        self.stat_useable_balance = self.balance

    def on_year_start(self):
        # Distribute this year's even slice at the start of each year after the inheritance, so the
        # income lands on the beneficiary's ledger for the year's return. Growth is applied in the
        # step stage (Investment.step), so the remaining balance keeps compounding.
        if self.years_remaining <= 0 or self.balance <= 0:
            self._finish()
            return

        distribution = self.withdraw(self.balance / self.years_remaining)
        self.years_remaining -= 1
        if distribution > 0:
            self.person.income.add(IncomeType.PRETAX_DISTRIBUTION, distribution, source="inherited")
            self.person.receive_cash(
                distribution,
                source=f"inherited retirement from {self.decedent_name}",
                kind=FlowKind.WITHDRAWAL,
                from_account=self,
                cause="inherited IRA 10-year distribution",
            )

        # Once the ten-year window closes (or the balance is exhausted), remove the account so it
        # stops stepping.
        if self.years_remaining <= 0 or self.balance <= 0:
            self._finish()

    def _finish(self):
        """Distribute any residual balance and remove the account from the simulation."""
        if self.balance > 0:
            residual = self.withdraw(self.balance)
            self.person.income.add(IncomeType.PRETAX_DISTRIBUTION, residual, source="inherited")
            self.person.receive_cash(
                residual,
                source=f"inherited retirement from {self.decedent_name}",
                kind=FlowKind.WITHDRAWAL,
                from_account=self,
                cause="inherited IRA final distribution",
            )
        self.model.event_log.add(
            Event(
                EventKind.INHERITANCE,
                person=self.person,
                account=self,
                cause=f"inherited from {self.decedent_name}",
                message=f"{self.person.name}'s inherited account from {self.decedent_name} fully distributed",
            )
        )
        self.remove()

    def _repr_html_(self):
        desc = "<ul>"
        desc += f"<li>Inherited from: {self.decedent_name}</li>"
        desc += f"<li>Balance: ${self.balance:,.2f}</li>"
        desc += f"<li>Years Remaining: {self.years_remaining}</li>"
        desc += "</ul>"
        return desc
