"""Read-only estimates for replacing spendable cash through the withdrawal waterfall."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class FundingRates:
    ordinary: float = 0.0
    planned_ordinary: float = 0.0
    capital_gain: float = 0.0
    dividend: float = 0.0
    registered_withholding: bool = False
    planned_dividend: float = 0.0

    def deferred_cost(self, growth: float, *, taxable_fraction: float = 1.0, penalty: float = 0.0) -> float:
        """Annual growth plus incremental tax per after-tax dollar, relative to planned withdrawal."""
        now = self.ordinary * taxable_fraction + penalty
        planned = self.planned_ordinary * taxable_fraction
        return growth + 100 * max(0.0, now - planned) / max(0.01, 1 - now)


@dataclass(frozen=True)
class FundingQuote:
    source: str
    balance: float
    cost_pct: float
    cash_fraction: float = 1.0


@dataclass(frozen=True)
class WithdrawalBucket:
    """One account balance eligible for a tax-sensitive waterfall draw."""

    phase: int
    balance: float
    withdraw: Callable[[float], float]
    cause: str
    taxable_fraction: float = 0.0
    penalty_rate: float = 0.0
    withhold: bool = False

    def quote(self, source: str, growth: float, rates: FundingRates) -> FundingQuote:
        return FundingQuote(
            source, self.balance,
            rates.deferred_cost(
                growth, taxable_fraction=self.taxable_fraction,
                penalty=self.penalty_rate * self.taxable_fraction,
            ),
        )


class CashFundingSource:
    """An owned position that can quote the dollars and cost of a waterfall draw."""

    @property
    def funding_owner(self):
        return self.owner

    def funding_quotes(self, when: date, rates: FundingRates) -> tuple[FundingQuote, ...]:
        return ()
