"""Corporate cash and dated obligations in the ordinary Life Model balance sheet."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from ..base_classes import FinancialAccount
from ..cash_funding import CashFundingSource, FundingQuote
from ..ledger import FlowKind
from ..lifeevents import LifeEvent
from ..model import Event, EventKind, LifeModelAgent, snap_money
from .corporate_investment import CorporateInterestAccount
from .corporate_tax import (
    non_capital_loss_carryforward_years,
    noneligible_dividend_refund,
    ontario_ccpc_interest_tax,
    ontario_ccpc_tax,
)
from .payroll import Pay, YearToDate, cents, monthly_pay


@dataclass
class Payable:
    amount: Decimal
    due: date
    paid: bool = False
    redeem_investments: bool = False


@dataclass(frozen=True)
class OperatingBalance:
    amount: Decimal
    due: date


@dataclass(frozen=True)
class DividendRefund:
    amount: Decimal
    due: date


def fiscal_year_end(year: int, month: int) -> date:
    return date(year, month, monthrange(year, month)[1])


class CorporateCashShortfall(ValueError):
    def __init__(self, corporation, on: date, obligation: str, amount: Decimal):
        self.corporation = getattr(corporation, "spec_id", None)
        self.on = on
        self.obligation = obligation
        self.amount = amount
        super().__init__(f"{corporation.name} needs CAD {amount:.2f} for {obligation} on {on.isoformat()}")


class Corporation(LifeModelAgent, CashFundingSource):
    def __init__(
        self,
        model,
        name: str,
        opening_cash: Decimal,
        *,
        shareholder=None,
        fiscal_year_end_month: int = 12,
        shortfall_dividends_from: date | None = None,
        active_tax_rate_pct: Decimal | None = None,
        business_limit: Decimal = Decimal(500000),
        prior_year_passive_income: Decimal = Decimal(0),
        non_capital_losses: dict[int, Decimal] | None = None,
    ):
        if opening_cash < 0:
            raise ValueError("Opening corporate cash cannot be negative")
        if not 1 <= fiscal_year_end_month <= 12:
            raise ValueError("Fiscal year-end month must be between 1 and 12")
        if active_tax_rate_pct is not None and not 0 <= active_tax_rate_pct <= 100:
            raise ValueError("Corporate active tax rate must be between 0 and 100 percent")
        if business_limit < 0:
            raise ValueError("Corporate business limit cannot be negative")
        if prior_year_passive_income < 0:
            raise ValueError("Prior-year corporate passive income cannot be negative")
        if non_capital_losses and any(amount < 0 for amount in non_capital_losses.values()):
            raise ValueError("Corporate non-capital loss carryforwards cannot be negative")
        super().__init__(model)
        self.name = name
        self.fiscal_year_end_month = fiscal_year_end_month
        self.shareholder = shareholder
        if shareholder is not None:
            self.model.registries.corporations.register(shareholder, self)
        self.shortfall_dividends_from = shortfall_dividends_from
        self.active_tax_rate_pct = active_tax_rate_pct
        self.active_tax_rates: dict[int, Decimal | None] = {}
        self.business_limit = cents(business_limit)
        self.passive_income_history: dict[int, Decimal] = {}
        if prior_year_passive_income:
            opening_fy = self.fiscal_year(date(model.start_year, model.start_month, 1))
            self.passive_income_history[opening_fy - 1] = cents(prior_year_passive_income)
        self.non_capital_losses: dict[int, Decimal] = {
            year: cents(amount) for year, amount in (non_capital_losses or {}).items() if amount > 0
        }
        self.bank = FinancialAccount(self, float(opening_cash))
        self.payables: dict[str, Payable] = {}
        self.operating_balances: dict[str, OperatingBalance] = {}
        self.payroll_ytd: dict[int, YearToDate] = {}
        self.operating_profit: dict[int, Decimal] = {}
        self.interest_accounts: list[CorporateInterestAccount] = []
        self.investments: CorporateInterestAccount | None = None
        self.investments_as_list = False
        self.investment_interest: dict[int, Decimal] = {}
        self.nerdtoh = Decimal(0)
        self.dividends_paid: dict[int, Decimal] = {}
        self.calendar_dividends_paid: dict[int, Decimal] = {}
        self.dividend_refunds: dict[int, DividendRefund] = {}
        self.charitable_gifts: dict[int, Decimal] = {}

    @property
    def cash(self) -> Decimal:
        return cents(Decimal(str(snap_money(self.bank.balance))))

    def _payable_label(self, key: str) -> str:
        return f"DatedPayable:{self.unique_id}:{key}"

    def _operating_label(self, key: str, amount: Decimal) -> str:
        if amount < 0:
            return f"DatedPayable:operating:{self.unique_id}:{key}"
        return f"CorporateReceivable:{self.unique_id}:{key}"

    def _dividend_refund_label(self, year: int) -> str:
        return f"CorporateDividendRefund:{self.unique_id}:{year}"

    def balance_sheet_lines(self):
        return [
            *((self._payable_label(key), -float(p.amount), self) for key, p in self.payables.items() if not p.paid),
            *(
                (self._operating_label(key, item.amount), float(item.amount), self)
                for key, item in self.operating_balances.items()
            ),
            *(
                (self._dividend_refund_label(year), float(refund.amount), self)
                for year, refund in self.dividend_refunds.items()
            ),
        ]

    def allows_shortfall_dividends(self, when: date) -> bool:
        return self.shortfall_dividends_from is not None and when >= self.shortfall_dividends_from

    def fiscal_year(self, when: date) -> int:
        """The closing year of the fiscal period containing this day."""
        return when.year + (when.month > self.fiscal_year_end_month)

    def accrue(self, key: str, amount: Decimal, due: date, *, redeem_investments: bool = False) -> None:
        if key in self.payables:
            raise ValueError(f"Duplicate obligation: {key}")
        if amount < 0:
            raise ValueError("Payable cannot be negative")
        self.payables[key] = Payable(amount, due, redeem_investments=redeem_investments)
        self.model.ledger.post(
            float(amount),
            FlowKind.TAX,
            from_account=self._payable_label(key),
            sink="CRA",
            cause=f"Accrue {key}, due {due.isoformat()}",
        )

    def _require_cash(self, amount: Decimal, on: date, obligation: str) -> None:
        if amount > self.cash:
            raise CorporateCashShortfall(self, on, obligation, amount - self.cash)

    def cash_obligations(self) -> Decimal:
        """Unpaid corporate obligations; expected receipts do not reduce cash reserves."""
        return sum((p.amount for p in self.payables.values() if not p.paid), Decimal(0)) + sum(
            (-item.amount for item in self.operating_balances.values() if item.amount < 0), Decimal(0)
        )

    def investment_account(self, target: str | None):
        if target is None and len(self.interest_accounts) == 1:
            return self.interest_accounts[0]
        for account in self.interest_accounts:
            if target is not None and getattr(account, "spec_id", None) == target:
                return account
        raise ValueError(f"Specify a configured investment account for {self.name}")

    @property
    def invested_cash(self) -> Decimal:
        return sum((account.value for account in self.interest_accounts), Decimal(0))

    def invest_surplus(self, on: date, cash_to_keep: Decimal, reference: str, target: str | None = None) -> None:
        account = self.investment_account(target)
        amount = max(Decimal(0), self.cash - self.cash_obligations() - cash_to_keep)
        if amount:
            account.transfer(on, amount, reference)

    def _redeem_for(self, amount: Decimal, on: date, reference: str) -> None:
        needed = amount - self.cash
        if needed <= 0:
            return
        available = self.invested_cash
        if available < needed:
            raise CorporateCashShortfall(self, on, reference, needed - available)
        for account in self.interest_accounts:
            take = min(needed, account.value)
            if take:
                account.transfer(on, -take, reference)
                needed -= take
            if not needed:
                break

    def _record(self, activity: str, on: date, **details) -> None:
        unpaid = sum((p.amount for p in self.payables.values() if not p.paid), Decimal(0))
        receivable = sum((b.amount for b in self.operating_balances.values() if b.amount > 0), Decimal(0))
        unpaid += sum((-b.amount for b in self.operating_balances.values() if b.amount < 0), Decimal(0))
        invested = self.invested_cash
        if self.interest_accounts or self.investment_interest or self.nerdtoh:
            details.update(investments_cad=str(invested), nerdtoh_cad=str(self.nerdtoh))
        refund_due = sum((claim.amount for claim in self.dividend_refunds.values()), Decimal(0))
        if self.dividends_paid or self.dividend_refunds:
            details.update(nerdtoh_cad=str(self.nerdtoh), dividend_refund_receivable_cad=str(refund_due))
        self.model.event_log.add(
            Event(
                EventKind.CORPORATE_ACTIVITY,
                person=self.shareholder,
                account=self,
                date=on.isoformat(),
                corporation=getattr(self, "spec_id", None),
                activity=activity,
                cash_cad=str(self.cash),
                payables_cad=str(unpaid),
                receivables_cad=str(receivable + refund_due),
                net_assets_cad=str(self.cash + invested + receivable + refund_due - unpaid),
                **details,
            )
        )

    def post_operating_cash(self, on: date, amount: Decimal, reference: str) -> None:
        """Record an operating amount recognized and settled on the same day."""
        self.record_operating_activity(on, amount, reference, on)

    def record_operating_activity(self, on: date, amount: Decimal, reference: str, due: date) -> None:
        """Recognize operating income or expense and post its cash movement if paid today."""
        if reference in self.operating_balances or due < on:
            raise ValueError("Duplicate operating balance or settlement before recognition")
        ledger = self.model.ledger
        cause = f"Corporate operating cash {reference} on {on.isoformat()}"
        target: FinancialAccount | str = self.bank
        if due > on:
            target = self._operating_label(reference, amount)
            self.operating_balances[reference] = OperatingBalance(amount, due)
        else:
            self._require_cash(-amount, on, reference)
            if amount >= 0:
                self.bank.deposit(float(amount))
            else:
                self.bank.withdraw(float(-amount))
        if amount >= 0:
            ledger.post(float(amount), FlowKind.BUSINESS_INCOME, to_account=target, source="Client", cause=cause)
        else:
            ledger.post(float(-amount), FlowKind.OTHER, from_account=target, sink="Operating expenses", cause=cause)
        self._change_profit(on, amount)
        if due == on:
            self._record("operating_cash", on, reference=reference, amount_cad=str(amount))
        else:
            self._record("operating_accrual", on, reference=reference, amount_cad=str(amount), due=due.isoformat())

    def settle_operating(self, reference: str, on: date) -> None:
        item = self.operating_balances[reference]
        amount = item.amount
        account = self._operating_label(reference, amount)
        self._require_cash(-amount, on, reference)
        if amount >= 0:
            self.bank.deposit(float(amount))
            source, target = account, self.bank
        else:
            self.bank.withdraw(float(-amount))
            source, target = self.bank, account
        self.model.ledger.post(
            float(abs(amount)),
            FlowKind.TRANSFER,
            from_account=source,
            to_account=target,
            cause=f"Settle corporate operating balance {reference} on {on.isoformat()}",
        )
        del self.operating_balances[reference]
        self._record("operating_settlement", on, reference=reference, amount_cad=str(amount))

    def operating_settlement_event(self, key: str, due: date, amount: Decimal) -> LifeEvent:
        event = LifeEvent(
            due.year, f"Settle {self.name} {key}", self.settle_operating, key, due, month=due.month, day=due.day
        )
        event.same_day_priority = -5 if amount >= 0 else -4
        return event

    def _change_profit(self, when: date, amount: Decimal) -> None:
        year = self.fiscal_year(when)
        self.operating_profit[year] = self.operating_profit.get(year, Decimal(0)) + amount

    def record_investment_transfer(self, on: date, reference: str, amount: Decimal) -> None:
        self._record("investment_transfer", on, reference=reference, amount_cad=str(amount))

    def record_investment_interest(self, on: date, amount: Decimal) -> None:
        year = self.fiscal_year(on)
        self.investment_interest[year] = self.investment_interest.get(year, Decimal(0)) + amount
        self._record("investment_interest", on, amount_cad=str(amount))

    def run_payroll(
        self,
        recipient,
        on: date,
        reference: str,
        gross: Decimal,
        withholding: Decimal,
        *,
        ei_insurable: bool,
        remits_on: date,
    ) -> str:
        policy = self.model.tax_policy_for(recipient)
        if recipient is not self.shareholder or getattr(policy, "owner", None) is not recipient:
            raise ValueError("Corporate payroll requires the shareholder's Ontario return policy")
        if recipient.is_deceased:
            raise ValueError("Corporate payroll requires a living recipient")
        year = on.year
        prior = self.payroll_ytd.get(year, YearToDate())
        pay, next_ytd = monthly_pay(
            gross,
            withholding,
            prior,
            year=policy.payroll_rate_year(year),
            ei_insurable=ei_insurable,
            rates=policy.payroll_rates(year),
        )
        key = self.pay_salary(recipient, pay, on, remits_on, reference=reference)
        self.payroll_ytd[year] = next_ytd
        self._change_profit(on, -pay.employer_cost)
        self._record(
            "payroll",
            on,
            reference=reference,
            gross_cad=str(pay.gross),
            net_cad=str(pay.net),
            cpp_cad=str(pay.cpp),
            cpp2_cad=str(pay.cpp2),
            employee_ei_cad=str(pay.ei),
            employer_ei_cad=str(pay.employer_ei),
            withholding_cad=str(pay.income_tax),
            employer_cost_cad=str(pay.employer_cost),
            remittance_cad=str(pay.remittance),
            due=remits_on.isoformat(),
        )
        return key

    def pay_salary(
        self, recipient, pay: Pay, payday: date, remittance_due: date, *, reference: str | None = None
    ) -> str:
        if remittance_due < payday:
            raise ValueError("A remittance date cannot precede payday")
        key = f"payroll:{reference}" if reference is not None else f"payroll:{recipient.unique_id}:{payday.isoformat()}"
        if key in self.payables:
            raise ValueError(f"Duplicate salary: {key}")
        policy = self.model.tax_policy_for(recipient)
        if getattr(policy, "record_payroll", None) is not None:
            policy.validate_payroll(recipient, payday, key, pay=pay)
        self._redeem_for(pay.net, payday, f"fund {key}")
        self.bank.withdraw(float(pay.net))
        recipient.receive_cash(
            float(pay.net), from_account=self.bank, kind=FlowKind.WAGE, cause=f"Net salary on {payday.isoformat()}"
        )
        self.accrue(key, pay.remittance, remittance_due, redeem_investments=True)
        if getattr(policy, "record_payroll", None) is not None:
            policy.record_payroll(pay, payday, key)
        return key

    def register_active_tax_rate(self, fiscal_year: int, rate_pct: Decimal | None) -> None:
        """Record the active-business corporate tax rate scheduled for ``fiscal_year``."""
        if rate_pct is not None and not 0 <= rate_pct <= 100:
            raise ValueError("Corporate active tax rate must be between 0 and 100 percent")
        self.active_tax_rates[fiscal_year] = rate_pct

    def _active_tax_rate_for(self, year: int) -> Decimal | None:
        if year in self.active_tax_rates:
            return self.active_tax_rates[year]
        configured = [
            (fiscal_year, rate)
            for fiscal_year, rate in sorted(self.active_tax_rates.items())
            if rate is not None and fiscal_year <= year
        ]
        if configured:
            return configured[-1][1]
        return self.active_tax_rate_pct

    def inherited_active_tax_rate(self, on: date) -> Decimal | None:
        """Explicit active-business rate carried forward from periods already closed before ``on``."""
        prior = [
            (fiscal_year, rate)
            for fiscal_year, rate in sorted(self.active_tax_rates.items())
            if rate is not None
            and (
                fiscal_year_end(fiscal_year, self.fiscal_year_end_month) < on
                or f"income-tax:{fiscal_year}" in self.payables
            )
        ]
        if prior:
            return prior[-1][1]
        return self.active_tax_rate_pct

    def prior_passive_income_for(self, fiscal_year: int) -> Decimal:
        """Adjusted aggregate investment income from the preceding fiscal year."""
        prior = fiscal_year - 1
        if prior in self.passive_income_history:
            return self.passive_income_history[prior]
        return self.investment_interest.get(prior, Decimal(0))

    def carryforward_losses_for(self, fiscal_year: int) -> dict[int, Decimal]:
        """Unexpired non-capital losses available in ``fiscal_year`` keyed by originating fiscal year."""
        window = non_capital_loss_carryforward_years()
        return {
            loss_year: amount
            for loss_year, amount in sorted(self.non_capital_losses.items())
            if amount > 0 and fiscal_year - window <= loss_year < fiscal_year
        }

    def available_non_capital_losses(self, fiscal_year: int) -> Decimal:
        """Unexpired non-capital losses available in ``fiscal_year`` (20-year window)."""
        return sum(self.carryforward_losses_for(fiscal_year).values(), Decimal(0))

    def _consume_non_capital_losses(self, fiscal_year: int, used: Decimal) -> None:
        window = non_capital_loss_carryforward_years()
        for loss_year in [y for y in self.non_capital_losses if y < fiscal_year - window]:
            del self.non_capital_losses[loss_year]
        remaining = used
        for loss_year in sorted(y for y in self.non_capital_losses if y < fiscal_year):
            if remaining <= 0:
                break
            available = self.non_capital_losses[loss_year]
            take = min(available, remaining)
            left = available - take
            if left > 0:
                self.non_capital_losses[loss_year] = left
            else:
                del self.non_capital_losses[loss_year]
            remaining -= take

    def _assess_income_tax(self, year: int, rate_pct: Decimal | None, *, for_projection: bool = False):
        fiscal_end = fiscal_year_end(year, self.fiscal_year_end_month)
        fiscal_start = fiscal_year_end(year - 1, self.fiscal_year_end_month) + timedelta(days=1)
        if for_projection and rate_pct is None and fiscal_start < date(2025, 1, 1):
            fiscal_start, fiscal_end = date(2027, 1, 1), date(2027, 12, 31)
        return ontario_ccpc_tax(
            self.operating_profit.get(year, Decimal(0)),
            self.investment_interest.get(year, Decimal(0)),
            start=fiscal_start,
            end=fiscal_end,
            gifts=self.charitable_gifts.get(year, Decimal(0)),
            available_non_capital_losses=self.available_non_capital_losses(year),
            prior_year_passive_income=self.prior_passive_income_for(year),
            business_limit=self.business_limit,
            active_rate_override_pct=rate_pct,
        )

    def _projected_income_tax(self, year: int) -> Decimal:
        """Unaccrued active-business and passive-interest corporate tax for ``year``."""
        if f"income-tax:{year}" in self.payables:
            return Decimal(0)
        return self._assess_income_tax(year, self._active_tax_rate_for(year), for_projection=True).total

    def dividend_capacity(self, on: date, *, redeem_investments: bool = True) -> Decimal:
        """Liquid assets available for a dividend after known payables and unaccrued active and passive tax."""
        year = self.fiscal_year(on)
        invested = self.invested_cash if redeem_investments else Decimal(0)
        projected_tax = self._projected_income_tax(year)
        return max(Decimal(0), self.cash + invested - self.cash_obligations() - projected_tax)

    def forecast_dividend_capacity(
        self,
        on: date,
        as_of: date,
        debits: Decimal = Decimal(0),
        *,
        redeem_investments: bool = True,
    ) -> Decimal:
        """Deduct committed forecast debits and unaccrued tax from fiscal years before ``on``."""
        earlier_tax = sum(
            (self._projected_income_tax(year) for year in range(self.fiscal_year(as_of), self.fiscal_year(on))),
            Decimal(0),
        )
        return max(
            Decimal(0),
            self.dividend_capacity(on, redeem_investments=redeem_investments) - debits - earlier_tax,
        )

    @property
    def funding_owner(self):
        return self.shareholder

    def funding_quotes(self, when, rates):
        if not self.allows_shortfall_dividends(when):
            return ()
        capacity = float(self.dividend_capacity(when))
        growth = 0.0
        invested = self.invested_cash
        if invested:
            # Passive tax that remains after the dividend refund reduces the deposit return.
            tax = ontario_ccpc_interest_tax(Decimal(100), Decimal(0))
            average_yield = sum(a.value * a.annual_yield_pct for a in self.interest_accounts) / invested
            growth = float(average_yield * (1 - (tax.total - tax.refundable) / 100))
        personal_tax = rates.dividend
        cost = growth + 100 * max(0.0, personal_tax - rates.planned_dividend) / max(0.01, 1 - personal_tax)
        return (FundingQuote("corporate_dividend", capacity, cost),)

    def pay_dividend(
        self,
        recipient,
        on: date,
        event_id: str,
        amount: Decimal,
        *,
        up_to_available: bool = False,
        redeem_investments: bool = False,
    ) -> Decimal:
        """Pay a dividend and return the cash transferred."""
        policy = self.model.tax_policy_for(recipient)
        if recipient is not self.shareholder or getattr(policy, "owner", None) is not recipient:
            raise ValueError("Corporate dividends require the shareholder's Ontario return policy")
        if recipient.is_deceased or amount <= 0:
            raise ValueError("A positive cash dividend requires a living shareholder")
        policy.validate_event(on, event_id)
        year = self.fiscal_year(on)
        if up_to_available:
            amount = min(amount, self.dividend_capacity(on, redeem_investments=redeem_investments))
            floor = recipient.withdrawal_floors.get("corporate_dividend", 0.0)
            if floor and self.allows_shortfall_dividends(on):
                spare = shortfall_dividend_capacity([recipient], on) - Decimal(str(floor))
                amount = min(amount, max(Decimal(0), spare))
        if not amount:
            return Decimal(0)
        if redeem_investments:
            self._redeem_for(amount, on, f"fund {event_id}")
        self._require_cash(amount, on, event_id)
        self.bank.withdraw(float(amount))
        recipient.receive_cash(
            float(amount),
            from_account=self.bank,
            kind=FlowKind.DIVIDEND,
            cause=f"Corporate dividend {event_id} paid on {on.isoformat()}",
        )
        policy.record_dividend(on, event_id, amount)
        self.dividends_paid[year] = self.dividends_paid.get(year, Decimal(0)) + amount
        self.calendar_dividends_paid[on.year] = self.calendar_dividends_paid.get(on.year, Decimal(0)) + amount
        self._record("dividend", on, reference=event_id, amount_cad=str(amount), fiscal_year=year)
        return amount

    def make_charitable_gift(
        self,
        on: date,
        event_id: str,
        amount: Decimal,
        charity: str,
        *,
        redeem_investments: bool = False,
        up_to_available: bool = False,
    ) -> Decimal:
        """Pay a cash gift to a registered charity, claimed against the fiscal year's taxable income.

        With ``up_to_available``, the gift is capped like a capped dividend: at liquid assets after known
        payables and tax on interest to date, less the shareholder's protected ending dividend capacity.
        Returns the amount given.
        """
        if amount <= 0:
            raise ValueError("A corporate charitable gift must be positive")
        if up_to_available:
            amount = min(amount, self.dividend_capacity(on, redeem_investments=redeem_investments))
            floor = self.shareholder.withdrawal_floors.get("corporate_dividend", 0.0) if self.shareholder else 0.0
            if floor and self.allows_shortfall_dividends(on):
                spare = shortfall_dividend_capacity([self.shareholder], on) - Decimal(str(floor))
                amount = min(amount, max(Decimal(0), spare))
            if not amount:
                return amount
        if redeem_investments:
            self._redeem_for(amount, on, f"fund {event_id}")
        self._require_cash(amount, on, event_id)
        self.bank.withdraw(float(amount))
        self.model.ledger.post(
            float(amount),
            FlowKind.GIFT,
            from_account=self.bank,
            sink=charity,
            cause=f"Corporate charitable gift {event_id} on {on.isoformat()}",
        )
        year = self.fiscal_year(on)
        self.charitable_gifts[year] = self.charitable_gifts.get(year, Decimal(0)) + amount
        self._record("charitable_gift", on, reference=event_id, amount_cad=str(amount), fiscal_year=year)
        return amount

    def accrue_income_tax(
        self,
        on: date,
        due: date,
        rate_pct: Decimal | None,
        *,
        refund_on: date | None = None,
        redeem_investments: bool = False,
        defer_dividend_refund: bool = False,
    ) -> str:
        fiscal_end = fiscal_year_end(on.year, self.fiscal_year_end_month)
        if on != fiscal_end:
            raise ValueError("Corporate tax must accrue on the corporation's fiscal year-end")
        fiscal_start = fiscal_year_end(on.year - 1, self.fiscal_year_end_month) + timedelta(days=1)
        prior_passive = self.prior_passive_income_for(on.year)
        assessment = self._assess_income_tax(on.year, rate_pct)
        tax = assessment.total
        refundable = assessment.refundable
        jurisdictions = {}
        if rate_pct is None:
            jurisdictions.update(
                federal_cad=str(assessment.active_federal),
                ontario_cad=str(assessment.active_ontario),
                federal_business_limit_cad=str(assessment.federal_business_limit),
                ontario_business_limit_cad=str(assessment.ontario_business_limit),
                prior_year_passive_income_cad=str(prior_passive),
            )
        if assessment.passive_income:
            jurisdictions.update(
                interest_cad=str(assessment.passive_income),
                taxable_interest_cad=str(assessment.taxable_interest),
                interest_federal_cad=str(assessment.interest_federal),
                interest_ontario_cad=str(assessment.interest_ontario),
                nerdtoh_added_cad=str(refundable),
            )
        gifts = self.charitable_gifts.get(on.year, Decimal(0))
        if gifts:
            jurisdictions.update(charitable_gifts_cad=str(gifts), gift_deduction_cad=str(assessment.gift_deduction))
        self.passive_income_history[on.year] = assessment.passive_income
        self._consume_non_capital_losses(on.year, assessment.non_capital_loss_used)
        if assessment.non_capital_loss_created:
            self.non_capital_losses[on.year] = assessment.non_capital_loss_created
            jurisdictions["non_capital_loss_created_cad"] = str(assessment.non_capital_loss_created)
        if assessment.non_capital_loss_used:
            jurisdictions["non_capital_loss_used_cad"] = str(assessment.non_capital_loss_used)
        carryforward_total = sum(self.non_capital_losses.values(), Decimal(0))
        if carryforward_total:
            jurisdictions["non_capital_loss_carryforward_cad"] = str(carryforward_total)
        pool = self.nerdtoh + refundable
        refund = Decimal(0) if defer_dividend_refund else self._dividend_refund_amount(on, refund_on, pool)
        key = f"income-tax:{on.year}"
        self.accrue(key, tax, due, redeem_investments=redeem_investments)
        self.nerdtoh = pool
        if not defer_dividend_refund and (dividends := self.dividends_paid.get(on.year)):
            jurisdictions.update(dividends_paid_cad=str(dividends), dividend_refund_cad=str(refund))
        if refund:
            self._book_dividend_refund(on, refund_on, refund)
        self._record(
            "income_tax",
            on,
            reference=key,
            taxable_income_cad=str(assessment.taxable_income),
            amount_cad=str(tax),
            fiscal_start=fiscal_start.isoformat(),
            fiscal_end=fiscal_end.isoformat(),
            due=due.isoformat(),
            **jurisdictions,
        )
        return key

    def _dividend_refund_amount(self, on: date, refund_on: date | None, pool: Decimal) -> Decimal:
        dividends = self.dividends_paid.get(on.year, Decimal(0))
        refund = noneligible_dividend_refund(dividends, pool) if dividends else Decimal(0)
        if refund and (refund_on is None or refund_on <= on):
            raise ValueError("Supply a dividend refund assessment date after the corporate fiscal close")
        return refund

    def _book_dividend_refund(self, on: date, refund_on: date | None, amount: Decimal) -> None:
        assert refund_on is not None
        self.nerdtoh -= amount
        self.dividend_refunds[on.year] = DividendRefund(amount, refund_on)
        self.model.ledger.post(
            float(amount),
            FlowKind.TAX,
            to_account=self._dividend_refund_label(on.year),
            source="CRA",
            cause=f"Accrue dividend refund for fiscal {on.year}",
        )

    def accrue_dividend_refund_after_bills(self, on: date, refund_on: date | None) -> None:
        """Include distributions paid for personal bills on the fiscal closing date."""
        refund = self._dividend_refund_amount(on, refund_on, self.nerdtoh)
        if refund:
            self._book_dividend_refund(on, refund_on, refund)
            self._record(
                "dividend_refund_accrual",
                on,
                fiscal_year=on.year,
                amount_cad=str(refund),
                dividends_paid_cad=str(self.dividends_paid[on.year]),
            )

    def settle_dividend_refund(self, year: int, on: date) -> None:
        refund = self.dividend_refunds.pop(year, None)
        if refund is None:
            return
        key = f"income-tax:{year}"
        liability = self.payables.get(key)
        account = self._dividend_refund_label(year)
        cause = f"Apply dividend refund for fiscal {year} on {on.isoformat()}"
        offset = Decimal(0)
        if liability is not None and not liability.paid:
            offset = min(refund.amount, liability.amount)
            liability.amount -= offset
            liability.paid = not liability.amount
            self.model.ledger.post(
                float(offset), FlowKind.TRANSFER, from_account=account, to_account=self._payable_label(key), cause=cause
            )
        cash = refund.amount - offset
        self.bank.deposit(float(cash))
        self.model.ledger.post(float(cash), FlowKind.TRANSFER, from_account=account, to_account=self.bank, cause=cause)
        self._record(
            "dividend_refund",
            on,
            fiscal_year=year,
            amount_cad=str(refund.amount),
            liability_offset_cad=str(offset),
            cash_received_cad=str(cash),
        )

    def dividend_refund_event(self, year: int, on: date) -> LifeEvent:
        event = LifeEvent(
            on.year,
            f"{self.name} dividend refund for fiscal {year}",
            self.settle_dividend_refund,
            year,
            on,
            month=on.month,
            day=on.day,
        )
        event.same_day_priority = -5
        return event

    def settle(self, key: str, when: date) -> bool:
        payable = self.payables[key]
        if payable.paid:
            return True
        if payable.amount > self.cash:
            return False
        self.bank.withdraw(float(payable.amount))
        payable.paid = True
        self.model.ledger.post(
            float(payable.amount),
            FlowKind.TRANSFER,
            from_account=self.bank,
            to_account=self._payable_label(key),
            cause=f"Pay {key} on {when.isoformat()}",
        )
        return True

    def settle_dated(self, key: str, on: date) -> None:
        payable = self.payables[key]
        if not payable.paid:
            if payable.redeem_investments:
                self._redeem_for(payable.amount, on, f"fund {key}")
            self._require_cash(payable.amount, on, key)
            self.settle(key, on)
            self._record("settlement", on, reference=key, amount_cad=str(payable.amount))

    def settlement_event(self, key: str, due: date) -> LifeEvent:
        event = LifeEvent(
            due.year, f"Settle {self.name} {key}", self.settle_dated, key, due, month=due.month, day=due.day
        )
        event.same_day_priority = -3
        return event


def _shortfall_corporations(owner, on: date):
    return sorted(
        (
            corp
            for corp in owner.corporations
            if corp.allows_shortfall_dividends(on)
        ),
        key=lambda corp: (str(getattr(corp, "spec_id", "")), corp.name, corp.unique_id),
    )


def shortfall_dividend_capacity(members, on: date) -> Decimal:
    """Dividend capacity of the corporations that fund the household's shortfalls."""
    return sum((corp.dividend_capacity(on) for _, corp in shortfall_dividend_sources(members, on)), Decimal(0))


def shortfall_dividend_sources(members, on):
    for owner in sorted(members, key=lambda person: (person.name, person.unique_id)):
        if owner.is_deceased or owner.model.tax_policy_for(owner) is None:
            continue
        if owner.primary_bank_account is None or owner.primary_bank_account.reserve:
            continue
        yield from ((owner, corp) for corp in _shortfall_corporations(owner, on))


def fund_shortfall_with_dividends(members, on: date, amount: float, reference: str) -> float:
    """Raise up to a dated household shortfall from opted-in corporations."""
    wanted = cents(Decimal(str(amount)))
    remaining = wanted
    for owner, corp in shortfall_dividend_sources(members, on):
        if remaining <= 0:
            break
        remaining -= corp.pay_dividend(
            owner,
            on,
            f"shortfall-dividend:{corp.unique_id}:{on.isoformat()}:{reference}",
            remaining,
            up_to_available=True,
            redeem_investments=True,
        )
    return float(wanted - remaining)
