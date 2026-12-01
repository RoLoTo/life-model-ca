"""Read-only estimates for replacing spendable cash through the withdrawal waterfall."""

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


class CashFundingSource:
    """An owned position that can quote the dollars and cost of a waterfall draw."""

    @property
    def funding_owner(self):
        return self.owner

    def funding_quotes(self, when: date, rates: FundingRates) -> tuple[FundingQuote, ...]:
        return ()
