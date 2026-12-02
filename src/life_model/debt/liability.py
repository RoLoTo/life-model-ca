# Copyright 2026 Spencer Williams
#
# Use of this source code is governed by an MIT license:
# https://github.com/sw23/life-model/blob/main/LICENSE

"""The common interface for amortizing and revolving liabilities."""

from abc import ABC, abstractmethod
from datetime import date
from decimal import ROUND_DOWN, Decimal
from math import isfinite
from typing import TYPE_CHECKING

from ..ledger import FlowKind
from ..model import LifeModelAgent, compound_interest

if TYPE_CHECKING:
    from ..asset import Asset
    from ..people.person import Person


class Liability(LifeModelAgent, ABC):
    """A debt with a booked balance and cash-funded optional prepayments."""

    yearly_interest_rate: float
    _prepayment_kind = FlowKind.DEBT_SERVICE
    _prepayment_cause = "debt prepayment"
    allocation_timings = ("month_end",)
    bill_order = 0

    @property
    def person(self) -> "Person | None":
        return getattr(self, "_borrower", None)

    @person.setter
    def person(self, owner: "Person | None") -> None:
        previous = self.person
        if previous is owner:
            return
        if previous is not None:
            previous.model.registries.liabilities.unregister(previous, self)
        self._borrower = owner
        if owner is not None:
            owner.model.registries.liabilities.register(owner, self)

    def remove(self):
        if self.person is not None:
            self.person.model.registries.liabilities.unregister(self.person, self)
        super().remove()

    @property
    @abstractmethod
    def balance(self) -> float:
        """Current booked amount owed."""

    @property
    def rate_pct(self) -> float:
        """Annual interest rate in percent on the servicing basis."""
        return self.yearly_interest_rate

    @property
    def effective_rate_pct(self) -> float:
        """Effective annual interest rate in percent on the monthly servicing basis."""
        return compound_interest(100, self.rate_pct, 12)

    @property
    def allocation_id(self) -> str | None:
        """Id used by standing cash allocation targets."""
        return getattr(self, "spec_id", None)

    @property
    def deductible_share(self) -> float:
        """Fraction of ongoing interest eligible by use of funds, before tax-return limits."""
        return 0.0

    @abstractmethod
    def service_month(self) -> float:
        """Apply the scheduled monthly payment and return the amount paid."""

    @property
    def housing_bill_asset(self) -> "Asset | None":
        """Asset whose regular housing bill includes this liability's payment."""
        return None

    def forecast_monthly_payment(self, paid: float, *, days: int) -> float:
        """Estimate the next scheduled payment from this month's actual servicing."""
        return paid if self.balance > 0 else 0.0

    def forecast_payoff_amount(self, when: date) -> float:
        """Quote a future payoff after debts have been serviced through the preceding month."""
        return self.payoff_amount(when)

    def prepay_capacity(self, when: date) -> float:
        """Maximum extra payment up to the payoff amount and any lender limits."""
        return max(0.0, self.payoff_amount(when))

    def prepay(self, amount: float | Decimal, when: date, *, payer: "Person | None" = None) -> float:
        """Pay up to amount from the payer's spendable bank cash (the owner by default)."""
        payer = self.person if payer is None else payer
        if payer.model is not self.model:
            raise ValueError("The prepayment payer must belong to the liability's model")
        if not isfinite(amount) or amount < 0:
            raise ValueError("The prepayment amount must be finite and non-negative")
        requested = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        target = min(float(requested), self.prepay_capacity(when))
        if target <= 0:
            return 0.0
        undrawn = payer.deduct_from_bank_accounts(
            target,
            kind=self._prepayment_kind,
            to_account=self,
            cause=self._prepayment_cause.format(when=when),
            include_reserve=False,
        )
        paid = self._apply_prepayment(target, undrawn, when)
        self._record_prepayment(paid, payer)
        return paid

    def _record_prepayment(self, paid: float, payer: "Person") -> None:
        """Attribute cash-payment statistics to the person who funded the payment."""

    @abstractmethod
    def _apply_prepayment(self, target: float, undrawn: float, when: date) -> float:
        """Apply the funded portion of an extra payment and return the amount applied."""

    def payoff_amount(self, when: date) -> float:
        """Quote the amount needed to clear the debt on the given date."""
        return self.balance

    @property
    def secured_by(self) -> "Asset | None":
        """Collateral that must be cleared when the asset is sold."""
        return None

    @property
    def _sale_payoff_label(self) -> str:
        return self.name

    def pay_off_from_sale(self, when: date, *, kind: FlowKind, cause: str) -> float:
        """Clear the liability from collateral proceeds without optional prepayment limits."""
        collateral = self.secured_by
        if collateral is None:
            raise ValueError("A sale payoff requires collateral")
        payoff = self.payoff_amount(when)
        self._clear_after_sale()
        self.model.ledger.post(
            payoff,
            kind,
            from_account=collateral,
            to_account=self,
            cause=f"{cause}: {self._sale_payoff_label} payoff",
            agent=self.person,
        )
        return payoff

    def _clear_after_sale(self) -> None:
        """Close the balance and any credit facility when collateral is sold."""
        raise NotImplementedError
