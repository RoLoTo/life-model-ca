"""Dated Canada Pension Plan retirement and Old Age Security payments."""

from datetime import date
from decimal import Decimal

from ..base_classes import Benefit
from ..model import Event, EventKind, month_index
from ..tax.ontario import money
from .rates import ontario_rates


class CanadianPension(Benefit):
    """A monthly Canadian pension whose starting entitlement is supplied by the claimant."""

    STATS_OWNED = frozenset({"stat_pension_income"})

    def __init__(
        self,
        owner,
        *,
        kind: str,
        starts: tuple[int, int],
        monthly_amount: Decimal,
        pay_day: int = 31,
        annual_index_pct: Decimal = Decimal(0),
        monthly_withholding: Decimal = Decimal(0),
    ):
        if kind not in ("cpp", "oas"):
            raise ValueError("Canadian pension must be CPP retirement or OAS")
        minimum_age = 60 if kind == "cpp" else 65
        if month_index(*starts) <= month_index(owner.birth_year + minimum_age, owner.birth_month):
            raise ValueError(f"{kind.upper()} cannot start before the month following age {minimum_age}")
        if not 1 <= pay_day <= 31 or annual_index_pct < 0 or not 0 <= monthly_withholding <= monthly_amount:
            raise ValueError("Invalid pension payment day, indexation or withholding")
        if monthly_amount <= 0:
            raise ValueError("The pension needs a positive monthly benefit")
        super().__init__(owner, f"{kind.upper()} retirement payment")
        self.kind = kind
        self.starts = starts
        self.monthly_amount = monthly_amount
        self.pay_day = pay_day
        self.annual_index_pct = annual_index_pct
        self.monthly_withholding = monthly_withholding
        self.stat_pension_income = 0.0

    def monthly_payment(self, when: date, *, rate_year: int) -> Decimal:
        amount = self.monthly_amount * (1 + self.annual_index_pct / 100) ** (when.year - self.starts[0])
        if self.kind == "oas" and month_index(when.year, when.month) > month_index(
            self.owner.birth_year + 75,
            self.owner.birth_month,
        ):
            amount *= 1 + ontario_rates(rate_year).oas_age_75_increase
        return money(amount)

    def is_eligible(self) -> bool:
        return not self.owner.is_deceased and (self.model.year, self.model.month) >= self.starts

    def get_annual_benefit(self) -> float:
        if not self.is_eligible():
            return 0.0
        year = self.model.year
        policy = self.model.tax_policy_for(self.owner)
        return float(12 * self.monthly_payment(date(year, self.model.month, 1), rate_year=policy.rate_year(year)))

    def forecast_cash(self, when: date) -> float:
        if not self.owner_alive_in(when) or (when.year, when.month) < self.starts:
            return 0.0
        policy = self.model.tax_policy_for(self.owner)
        return float(self.monthly_payment(when, rate_year=policy.rate_year(when.year)) - self.monthly_withholding)

    def pay(self, when: date) -> None:
        policy = self.model.tax_policy_for(self.owner)
        recipient = self.owner
        if self.owner.is_deceased:
            if (when.year, when.month) != getattr(policy, "death_period", None):
                return
            recipient = policy.estate_payer
        if (when.year, when.month) < self.starts:
            return
        if getattr(policy, "owner", None) is not self.owner:
            raise ValueError("Canadian pensions require the owner's Ontario income tax policy")
        amount = self.monthly_payment(when, rate_year=policy.rate_year(when.year))
        token = f"canadian-pension:{self.kind}:{when.isoformat()}"
        policy.record_pension(when, token, self.kind, amount, self.monthly_withholding)
        net = amount - self.monthly_withholding
        self.receive_payment(
            float(net),
            source=self.kind.upper(),
            cause=f"{self.kind.upper()} retirement benefit paid on {when.isoformat()}",
            recipient=recipient,
        )
        self.stat_pension_income += float(amount)
        self.model.event_log.add(
            Event(
                EventKind.CANADIAN_PENSION_PAID,
                person=self.owner,
                account=self,
                date=when.isoformat(),
                program=self.kind,
                gross_cad=str(amount),
                withheld_cad=str(self.monthly_withholding),
                net_cad=str(net),
            )
        )

    def payment_events(self):
        return self.monthly_payment_events(self.starts, self.pay_day, self.pay, priority=-6)
