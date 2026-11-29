# Copyright 2026 Spencer Williams
#
# Use of this source code is governed by an MIT license:
# https://github.com/sw23/life-model/blob/main/LICENSE

"""The common interface for amortizing and revolving liabilities."""

from abc import ABC, abstractmethod
from datetime import date
from decimal import Decimal
from math import isfinite
from typing import TYPE_CHECKING

from ..ledger import FlowKind
from ..model import LifeModelAgent

if TYPE_CHECKING:
    from ..people.person import Person


class Liability(LifeModelAgent, ABC):
    """A debt with a booked balance and cash-funded optional prepayments."""

    person: "Person"
    yearly_interest_rate: float
    _prepayment_kind = FlowKind.DEBT_SERVICE
    _prepayment_cause = "debt prepayment"

    @property
    @abstractmethod
    def balance(self) -> float:
        """Current booked amount owed."""

    @property
    def rate_pct(self) -> float:
        """Annual interest rate in percent on the servicing basis."""
        return self.yearly_interest_rate

    @property
    def deductible_share(self) -> float:
        """Fraction of ongoing interest eligible by use of funds, before tax-return limits."""
        return 0.0

    @abstractmethod
    def service_month(self) -> float:
        """Apply the scheduled monthly payment and return the amount paid."""

    def prepay_capacity(self, when: date) -> float:
        """Maximum extra payment against the booked balance under the lender's limits."""
        return max(0.0, self.balance)

    def prepay(self, amount: float | Decimal, when: date) -> float:
        """Pay up to amount from the owner's non-reserve bank cash and return the amount applied."""
        if not isfinite(amount) or amount < 0:
            raise ValueError("The prepayment amount must be finite and non-negative")
        target = min(float(amount), self.prepay_capacity(when))
        if target <= 0:
            return 0.0
        paid = target - self.person.deduct_from_bank_accounts(
            target, kind=self._prepayment_kind, to_account=self, cause=self._prepayment_cause, include_reserve=False
        )
        self._apply_prepayment(paid, when)
        return paid

    @abstractmethod
    def _apply_prepayment(self, paid: float, when: date) -> None:
        """Apply the cash drawn for an extra payment to the liability."""

    def payoff_amount(self, when: date) -> float:
        """Quote the amount needed to clear the debt on the given date."""
        return self.balance
