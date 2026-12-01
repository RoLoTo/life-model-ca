# Copyright 2026 Spencer Williams
#
# Use of this source code is governed by an MIT license:
# https://github.com/sw23/life-model/blob/main/LICENSE

"""Owned assets and settlement of secured debt on sale."""

from abc import ABC, abstractmethod
from datetime import date
from typing import TYPE_CHECKING

from .ledger import FlowKind
from .model import LifeModelAgent

if TYPE_CHECKING:
    from .debt.liability import Liability
    from .people.person import Person


class Asset(LifeModelAgent, ABC):
    """An owned asset whose net sale proceeds flow into the owner's bank."""

    def __init__(self, owner: "Person"):
        super().__init__(owner.model)
        self.person = owner
        self.sold = False
        self.model.registries.assets.register(owner, self)

    @property
    @abstractmethod
    def value(self) -> float:
        """Current market value, zero after disposal."""

    @property
    def secured_liabilities(self) -> list["Liability"]:
        """The owner's liabilities secured by this asset."""
        return [debt for debt in self.person.liabilities if debt.secured_by is self]

    @abstractmethod
    def sell(self, *, when: date | None = None) -> float:
        """Apply the asset's tax treatment and settle its sale."""

    def _settle_sale(self, sale_price: float, costs: float, when: date, *, kind: FlowKind, cause: str) -> float:
        """Pay closing costs and secured debt, then settle the net with the owner."""
        self.model.ledger.post(costs, kind, from_account=self, sink="selling costs", cause=cause, agent=self.person)
        proceeds = sale_price - costs
        for debt in self.secured_liabilities:
            proceeds -= debt.pay_off_from_sale(when, kind=kind, cause=cause)
        if proceeds > 0:
            self.person.receive_cash(proceeds, source=cause, kind=FlowKind.SALE, from_account=self, cause=cause)
        elif proceeds < 0:
            from .people.tax_unit import TaxUnit

            payoff_cause = f"{cause}: underwater payoff"
            unpaid = TaxUnit.for_member(self.person).pay_bills(
                -proceeds, kind=kind, to_account=self, cause=payoff_cause
            )
            self.person.add_debt(unpaid, to_account=self, cause=payoff_cause, defer_until_next_month=True)
        return proceeds

    def _remove_after_sale(self) -> None:
        self.sold = True
        self.model.registries.assets.unregister(self.person, self)
