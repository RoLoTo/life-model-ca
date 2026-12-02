"""Read-only scheduled cash forecast for an allocator's spendable bank cash."""

from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from heapq import merge
from itertools import takewhile
from typing import NamedTuple

from .account.bank import BankAccount
from .account.cash_reserve import CashReserve
from .base_classes import Benefit
from .canada.payroll import YearToDate, monthly_pay
from .debt.terms import amortizing_payment, mortgage_rate_on_monthly_basis
from .model import month_index, round_money
from .tax.ontario import money
from .tax.payments import SETTLEMENT_MONTH
from .work.job import _month


@dataclass(frozen=True, kw_only=True)
class CashAllocationLiquidity:
    """Protect cash needed through dated bills in the next lookahead_months months."""

    lookahead_months: int
    price_replacement_cash: bool = False

    def __post_init__(self):
        if type(self.lookahead_months) is not int or self.lookahead_months < 1:
            raise ValueError("Liquidity lookahead_months must be a positive integer")


class Earmark(NamedTuple):
    until: date
    amount: float
    deduction_year: int | None = None


def _period(index: int) -> tuple[int, int]:
    year, month = divmod(index, 12)
    return year, month + 1


class _JobPay(NamedTuple):
    start: tuple[int, int] | None
    end: tuple[int, int] | None
    salary: float
    take_home: float
    expense_fraction: float | None

    @classmethod
    def current(cls, job):
        pay = job._booked_this_month()
        ratio = (
            max(0.0, 1 - (pay.elective + pay.after_tax + pay.wage_exclusions + pay.withheld) / pay.gross)
            if pay is not None and pay.gross
            else 1.0
        )
        expense_fraction = None
        if job.kind == "self_employed":
            expense_fraction = job._expenses_now() / job.salary.base if job.salary.base else 0.0
        return cls(job.start, job.end, job.salary.base, ratio, expense_fraction)


def _wages(jobs, retires, period):
    gross = net = 0.0
    if period >= retires:
        return gross, net
    for job in jobs.values():
        if (job.start and period < job.start) or (job.end and period > job.end):
            continue
        base = job.salary / 12
        if job.expense_fraction is None:
            gross += base
            net += base * job.take_home
        else:
            net += base * (1 - job.expense_fraction)
    return gross, net


def _change_jobs(jobs, event, period):
    if event.action == "retire":
        jobs.clear()
        return 0.0
    severance = 0.0
    if event.stop and jobs.pop(event.job, None) is not None:
        severance = event.severance
    if event.job in jobs and event.salary_annual is not None:
        jobs[event.job] = jobs[event.job]._replace(salary=event.salary_annual)
    if event.new_job is not None:
        job = event.new_job
        jobs[job.id or id(event)] = _JobPay(
            _month(job.start_year, first=True) or period,
            _month(job.end_year, first=False),
            job.salary_annual,
            1.0,
            None,
        )
    return severance


def _plan_amounts(plans, year, month, gross, contributed):
    for plan in plans:
        if month not in plan.months or not plan.active(year, month):
            continue
        if plan.pct_of_pay is not None:
            yield gross * plan.pct_of_pay / 100
            continue
        key = (plan, year)
        to_date = contributed.get(key, plan.contributed_ytd(year))
        amount = max(0.0, plan.annual_target(year) - to_date) / max(1, plan._remaining_months(year, month))
        contributed[key] = to_date + amount
        yield amount


@dataclass
class _Mortgage:
    balance: float
    rate: float
    months: int
    payment: float

    def service(self):
        due = self.balance * (1 + self.rate / 1200)
        paid = min(due, self.payment)
        self.balance = max(0.0, due - paid)
        self.months = max(0, self.months - 1)
        return paid


def _bought_home(event):
    home = event.home
    price = home.purchase_price
    value = home.current_value if home.current_value is not None else price
    costs = home.expenses
    tax = costs.property_tax_annual
    if tax is None:
        tax = (costs.assessed_value if costs.assessed_value is not None else value) * costs.property_tax_pct / 100
    insurance = costs.insurance_annual if costs.insurance_annual is not None else value * costs.insurance_pct / 100
    operating = (tax + insurance + costs.maintenance_annual + costs.improvement_annual) / 12 + costs.hoa_monthly
    operating += home.pmi_monthly or 0
    terms = home.mortgage
    funding = event.cash_funding
    mortgage = None
    if funding is not None:
        balance = min(float(funding.mortgage_limit), price - float(funding.minimum_down_payment))
        months, quoted, basis = funding.term_years * 12, funding.rate_pct, funding.rate_compounding
        payment, extra = None, 0.0
    elif terms is not None:
        balance = terms.balance
        if balance is None:
            balance = terms.original_amount if terms.original_amount is not None else price - home.down_payment
        months = terms.remaining_months or terms.term_months or (terms.term_years or 0) * 12
        quoted, basis = terms.rate_pct, terms.rate_compounding
        payment = None if terms.payment_monthly is None else terms.payment_monthly - (terms.escrow_monthly or 0)
        extra = terms.extra_principal_monthly
    if (funding is not None or terms is not None) and balance > 0:
        rate = mortgage_rate_on_monthly_basis(quoted, basis)
        if payment is None and months:
            payment = amortizing_payment(balance, rate, months)
        if payment is not None:
            mortgage = _Mortgage(balance, rate, months, payment + extra)
    return operating, mortgage


class _BridgedPayoff(NamedTuple):
    cash_due: float
    credit: float
    cash_floor: float

    def required_before(self, required_after: float) -> float:
        # Any cash above the event's floor pays the mortgage before the bridge funds the gap.
        # To retain more than the floor after payoff, fund the entire unreplaced balance in cash.
        if required_after > self.cash_floor:
            return self.cash_due + required_after
        return max(0.0, self.cash_due + self.cash_floor - self.credit)


_HOUSING_ACTIONS = frozenset(("buy_home", "renew_mortgage", "pay_mortgage_at_maturity", "repay_bridge"))
_CHANGE_ACTIONS = _HOUSING_ACTIONS | frozenset(("change_spending", "retire", "change_job"))
_EXPENSE_ACTIONS = frozenset(("one_time_expense", "recurring_expense"))
_CASH_ACTIONS = frozenset(
    (
        "rrsp_contribute",
        "contribute",
        "charitable_gift",
        "reserve_cash",
        "convert_currency",
        "exercise_private_options",
        "corporate_payroll",
        "corporate_pay_dividend",
        "corporate_charitable_gift",
        "corporate_operating_cash",
        "withdraw_registered",
    )
)


def _month_flows(schedule, year, month, person, cache):
    """Compile schedule inputs once per month, invalidated when its queued events change."""
    queued = schedule.events_in_month(year, month)
    if not queued:
        return ()
    key = (person, year, month)
    cached = cache.get(key)
    if cached is not None and cached[0] is queued:
        return cached[1]
    flows = []
    person_id = getattr(person, "spec_id", None)
    add_expense = person.spending.add_expense
    for occurrence in sorted(queued, key=lambda e: (e.stage != "pre_step", e.stage == "post_step", e.day or 1)):
        source = getattr(occurrence, "spec_source", None)
        actor = getattr(occurrence.event, "__self__", None)
        if (
            isinstance(actor, Benefit)
            and actor.owner is person
            and occurrence.event_args
            and isinstance(occurrence.event_args[0], date)
        ):
            on = occurrence.event_args[0]
            flows.append((on.day, "benefit", (actor, on)))
        if source is None:
            if isinstance(actor, CashReserve) and actor.owner is person:
                flows.append((occurrence.day or 1, "cash_reserve", actor))
            if occurrence.event == add_expense and occurrence.event_args:
                flows.append((occurrence.day or 1, "bill", (occurrence.stage == "post_step", occurrence.event_args[0])))
            continue
        if getattr(source, "person", None) != person_id:
            continue
        day = occurrence.day or 1
        action = getattr(source, "action", None)
        if action in _EXPENSE_ACTIONS:
            amount = source.amount if action == "one_time_expense" else source.amount_annual
            flows.append((day, "bill", (False, amount)))
        elif action in _CHANGE_ACTIONS or action in _CASH_ACTIONS:
            flows.append((day, action, source))
    result = tuple(flows)
    cache[key] = queued, result
    return result


class _Housing:
    def __init__(self, person, housing, debts, *, horizon, dynamic):
        self.housing = housing
        self.debts = {debt: paid for debt, paid in (debts or {}).items()}
        self.monthly_costs = {}
        bank = person.primary_bank_account
        self.can_draw = bank is not None and not bank.reserve
        self.bridge_payments = defaultdict(float)
        self.bridge_credit_used = defaultdict(float)
        self.rentals = []
        self.rental_costs = {}
        self.mortgages = {}
        self.new_costs = {}
        for home in person.homes:
            if home.sold:
                continue
            key = home.spec_id if getattr(home, "spec_id", None) is not None else id(home)
            if home.ontario_rental is not None:
                self.housing -= home.year_payment.get("rental_operating_cost", 0.0)
                self.rentals.append(home.ontario_rental)
            mortgage = home.mortgage
            if mortgage is not None:
                self.housing -= home.year_payment.get("mortgage", 0.0)
                self.mortgages[key] = _Mortgage(
                    mortgage.principal,
                    mortgage.rate_pct,
                    mortgage.remaining_months,
                    mortgage.monthly_payment + mortgage.extra_principal_monthly,
                )

        self.flat_mortgage_cost = None
        if not dynamic and all(m.balance >= horizon * m.payment for m in self.mortgages.values()):
            self.flat_mortgage_cost = sum(m.payment for m in self.mortgages.values())

    def monthly_cost(self, year, month):
        if year not in self.rental_costs:
            self.rental_costs[year] = sum(
                float(cost - rent) for rent, cost in (r.month_amounts(year) for r in self.rentals)
            )
        days = monthrange(year, month)[1] if self.debts else 0
        if self.flat_mortgage_cost is not None:
            key = (year, days)
            if key not in self.monthly_costs:
                self.monthly_costs[key] = (
                    self.housing + self.rental_costs[year] + self.flat_mortgage_cost + self.debt_cost(days)
                )
            return self.monthly_costs[key]
        return (
            self.housing
            + sum(self.new_costs.values())
            + self.debt_cost(days)
            + sum(mortgage.service() for mortgage in self.mortgages.values())
            + self.rental_costs[year]
        )

    def debt_cost(self, days):
        return sum(debt.forecast_monthly_payment(paid, days=days) for debt, paid in self.debts.items())

    def apply(self, source, items, on):
        action = source.action
        if action == "buy_home":
            key = source.home.id or id(source)
            operating, mortgage = _bought_home(source)
            self.new_costs[key] = operating
            if mortgage is not None:
                self.mortgages[key] = mortgage
        elif action == "renew_mortgage":
            mortgage = self.mortgages.get(source.home)
            if mortgage is not None:
                paydown = source.principal_paydown
                if source.target_principal is not None:
                    paydown = max(0.0, mortgage.balance - source.target_principal)
                paydown = min(paydown, mortgage.balance)
                mortgage.balance -= paydown
                mortgage.months = source.amortization_months or mortgage.months
                mortgage.rate = mortgage_rate_on_monthly_basis(source.rate_pct, source.rate_compounding)
                mortgage.payment = (
                    amortizing_payment(mortgage.balance, mortgage.rate, mortgage.months) if mortgage.months else 0
                )
                return paydown
        elif action == "pay_mortgage_at_maturity":
            mortgage = self.mortgages.pop(source.home, None)
            if mortgage is None or mortgage.balance <= 0:
                return 0.0
            principal = mortgage.balance
            replacement = items.get(source.replace_with)
            replaced = 0.0
            if replacement is not None:
                limit = principal if source.replace_principal is None else source.replace_principal
                available = max(0.0, replacement.get_available_credit() - self.bridge_credit_used[replacement])
                replaced = min(principal, limit, available)
                self.bridge_credit_used[replacement] += replaced
            payoff = round_money(principal - replaced) + source.interest_due
            bridge = items.get(source.bridge)
            if bridge is not None and self.can_draw:
                credit = max(0.0, bridge.get_available_credit() - self.bridge_credit_used[bridge])
                if credit > 0:
                    return _BridgedPayoff(payoff, credit, source.cash_floor)
            return payoff
        elif action == "repay_bridge":
            line = items.get(source.bridge)
            if line is not None:
                payoff = max(0.0, line.forecast_payoff_amount(on) - self.bridge_payments[line])
                payment = payoff if source.amount is None else min(payoff, source.amount)
                self.bridge_payments[line] += payment
                if payment == payoff:
                    self.debts.pop(line, None)
                return payment
        return 0.0


class LiquidityForecast:
    """Prefix cash requirements through scheduled bills and independent earmarks."""

    def __init__(
        self,
        person,
        schedule,
        when,
        lookahead,
        housing,
        debts,
        *,
        holds_ontario_tax,
        cache,
        schedule_cache=None,
    ):
        self.start = month_index(when.year, when.month)
        self.end = min(self.start + lookahead, month_index(person.model.end_year, 12))
        self.person = person
        self.when = when
        self.housing = housing, debts
        self.flows = defaultdict(list)
        self.anchors = []
        self.dynamic_deadlines = []
        self.changes = defaultdict(list)
        self.rrsp = defaultdict(float)
        self.plans = [p for p in person.contribution_plans if p.source == "bank"]
        self.period_flows = []
        self.projected_through = self.start
        self.projection = None
        self.has_bridged_payoff = False
        self.dynamic_housing = False
        self.rate_cache = {} if cache is None else cache
        self.schedule_cache = {} if schedule_cache is None else schedule_cache
        self.items = getattr(getattr(person.model, "household", None), "items", {})
        tax = person.model.tax_policy_for(person)
        tax = tax if getattr(tax, "owner", None) is person else None
        self._schedule_flows(schedule, tax, self.rate_cache, self.schedule_cache)
        if tax is not None:
            for entry in tax.tax_obligations_for_owner():
                balance = float(entry.balance - entry.amount_settled)
                self._tax_flow(entry.settlement, balance, holds_ontario_tax)
        elif person.taxes_owed or person.tax_refund_due:
            year = when.year + (when.month >= SETTLEMENT_MONTH)
            self._tax_flow(date(year, SETTLEMENT_MONTH, monthrange(year, SETTLEMENT_MONTH)[1]), person.taxes_owed, True)
            self._tax_flow(
                date(year, SETTLEMENT_MONTH, monthrange(year, SETTLEMENT_MONTH)[1]), -person.tax_refund_due, True
            )

    def in_window(self, on):
        return self.start < month_index(on.year, on.month) <= self.end

    def _tax_flow(self, due, balance, held):
        if balance and self.in_window(due):
            index = month_index(due.year, due.month)
            self.flows[index].append((due.day, 0.0 if held and balance > 0 else balance))
            if balance > 0:
                self.anchors.append((index, due.day))

    def _project(self):
        person = self.person
        spending = person.spending
        housing = _Housing(person, *self.housing, horizon=self.end - self.start, dynamic=self.dynamic_housing)
        jobs = {
            getattr(job, "spec_id", None) or id(job): _JobPay.current(job) for job in person.jobs if not job.retired
        }
        retires = person.get_period_at_age(person.retirement_age)
        contributed = {}
        base_spending = spending.month_base()
        category_costs = {
            year: sum(line.annual_amount / 12 for line in spending.categories.values() if line.active(year))
            for year in range(self.when.year, _period(self.end)[0] + 1)
        }
        for index in range(self.start + 1, self.end + 1):
            period = _period(index)
            year, month = period
            gross, net = _wages(jobs, retires, period) if jobs else (0.0, 0.0)
            flows = list(self.flows.get(index, ()))
            benefit_cash = sum(benefit.forecast_recurring_cash(date(year, month, 1)) for benefit in person.benefits)
            if net or benefit_cash:
                flows.append((0, -net - benefit_cash))
            stopped = {}
            jobs_changed = False
            for slot, day, source in self.changes.get(index, ()):
                action = source.action
                if action == "change_spending":
                    if source.amount_annual is not None:
                        base_spending = source.amount_annual / 12
                    else:
                        base_spending *= 1 + source.change_pct / 100
                elif action in ("retire", "change_job"):
                    jobs_changed = True
                    if action == "retire":
                        stopped.update(jobs)
                    elif source.stop and source.job in jobs:
                        stopped[source.job] = jobs[source.job]
                    severance = _change_jobs(jobs, source, period)
                    if severance:
                        flows.append((slot, -severance))
                else:
                    amount = housing.apply(source, self.items, date(year, month, day))
                    if amount:
                        flows.append((slot, amount))
                        self.anchors.append((index, slot))
                        self.has_bridged_payoff |= isinstance(amount, _BridgedPayoff)
            if jobs_changed:
                gross_end, net_end = _wages(stopped | jobs, retires, period)
                flows.append((31.5, net - net_end))
                gross = gross_end
            contributions = sum(_plan_amounts(self.plans, year, month, gross, contributed)) if self.plans else 0.0
            if contributions > 0:
                self.anchors.append((index, 32))
            flows.append((32, base_spending + category_costs[year] + housing.monthly_cost(year, month) + contributions))
            if len(flows) > 1:
                flows.sort(key=lambda flow: flow[0])
            yield [((index, day), amount) for day, amount in flows]

    def reserve(self, earmarks, *, draft_payable_on=None, through_window=False):
        """Peak net outflow through the last bill, including cash used at each earmark deadline."""
        overlays = []
        beyond_window = 0.0
        covered = self.rrsp.copy()
        for until, amount, deduction_year in sorted(earmarks, key=lambda earmark: earmark.until):
            if deduction_year is not None:
                overlap = min(amount, covered[deduction_year])
                amount -= overlap
                covered[deduction_year] -= overlap
            if amount <= 0:
                continue
            index = month_index(until.year, until.month)
            if index > self.end:
                beyond_window += amount
            else:
                day = 32 if until.day == monthrange(until.year, until.month)[1] else until.day
                overlays.append(((index, day), amount))
        provisional = []
        if overlays:
            provisional.append(overlays[-1][0])
        if draft_payable_on is not None:
            due = draft_payable_on
            provisional.append((month_index(due.year, due.month), due.day))
        last = max((*self.anchors, *provisional), default=(self.start, 0))
        if through_window:
            last = (self.end, 32)
        through = self.end if self.plans else max(last[0], *self.dynamic_deadlines, self.start)
        if self.projected_through < through:
            if self.projection is None:
                self.projection = self._project()
            for _ in range(self.projected_through, through):
                self.period_flows.extend(next(self.projection))
            self.projected_through = through
            last = max(last, max(self.anchors, default=(self.start, 0)))
        flows = merge(self.period_flows, overlays, key=lambda flow: flow[0]) if overlays else self.period_flows
        if self.has_bridged_payoff:
            # Walk back from the final obligation to size the cash needed on each side of a payoff.
            required = 0.0
            for _, amount in reversed(list(takewhile(lambda flow: flow[0] <= last, flows))):
                if isinstance(amount, _BridgedPayoff):
                    required = amount.required_before(required)
                else:
                    required = max(0.0, required + amount)
            return beyond_window + required
        net = peak = 0.0
        for key, amount in flows:
            if key > last:
                break
            net += amount
            peak = max(peak, net)
        return beyond_window + peak

    def _payroll_result(self, tax, corp, year, source, payrolls):
        payroll_key = (corp, year)
        prior = payrolls.get(payroll_key, corp.payroll_ytd.get(year)) or YearToDate()
        key = (payroll_key, source.id, source.gross, source.withholding, source.ei_insurable, prior)
        if key not in self.rate_cache:
            rate_key = (tax, year)
            if rate_key not in self.rate_cache:
                self.rate_cache[rate_key] = tax.payroll_rates(year)
            self.rate_cache[key] = monthly_pay(
                source.gross,
                source.withholding,
                prior,
                year=tax.payroll_rate_year(year),
                rates=self.rate_cache[rate_key],
                ei_insurable=source.ei_insurable,
            )
        pay, payrolls[payroll_key] = self.rate_cache[key]
        return pay

    def _forecast_dividend_capacity(self, corp, on, debits, *, redeem_investments, up_to_available):
        from .canada.corporation import shortfall_dividend_sources

        available = corp.forecast_dividend_capacity(
            on, self.when, debits[corp], redeem_investments=redeem_investments
        )
        if up_to_available and available > 0:
            floor = self.person.withdrawal_floors.get("corporate_dividend", 0.0)
            if floor and corp.allows_shortfall_dividends(on):
                combined = sum(
                    (
                        other.forecast_dividend_capacity(on, self.when, debits[other])
                        for _, other in shortfall_dividend_sources([self.person], on)
                    ),
                    Decimal(0),
                )
                available = min(available, max(Decimal(0), combined - Decimal(str(floor))))
        return available

    def affordable_replacement_cash(self, score, marginal, schedule):
        """Cash available through consecutive affordable withdrawal tiers."""
        from .cash_funding import FundingRates
        from .people.tax_unit import TaxUnit

        person = self.person
        unit = TaxUnit.for_member(person)
        tax = person.model.tax_policy_for(person)
        rates = FundingRates(ordinary=marginal, planned_ordinary=marginal, capital_gain=marginal / 2)
        window_debits = defaultdict(Decimal)
        if getattr(tax, "owner", None) is person:
            debits = defaultdict(Decimal)
            payrolls = {}
            dividends = {}
            for year in range(self.when.year, _period(self.end)[0] + 1):
                ordinary = total = Decimal(0)
                first = self.when.month + 1 if year == self.when.year else 1
                for month in range(first, 13):
                    in_window = month_index(year, month) <= self.end
                    for day, action, source in _month_flows(schedule, year, month, person, self.schedule_cache):
                        if action == "withdraw_registered":
                            ordinary = max(ordinary, source.taxable_income_target or 0)
                        elif action == "corporate_payroll":
                            corp = self.items[source.corporation]
                            pay = self._payroll_result(tax, corp, year, source, payrolls)
                            debits[corp] += pay.employer_cost
                            if in_window:
                                window_debits[corp] += pay.employer_cost
                        elif action == "corporate_charitable_gift":
                            corp = self.items[source.corporation]
                            on = date(year, month, day)
                            gift = source.amount
                            if source.up_to_available:
                                gift = min(
                                    gift,
                                    self._forecast_dividend_capacity(
                                        corp,
                                        on,
                                        debits,
                                        redeem_investments=source.redeem_investments,
                                        up_to_available=True,
                                    ),
                                )
                            debits[corp] += gift
                            if in_window:
                                window_debits[corp] += gift
                        elif action == "corporate_operating_cash":
                            corp = self.items[source.corporation]
                            outflow = max(Decimal(0), -source.amount)
                            if outflow:
                                debits[corp] += outflow
                                if in_window:
                                    window_debits[corp] += outflow
                        elif action == "corporate_pay_dividend":
                            corp = self.items[source.corporation]
                            on = date(year, month, day)
                            if source.taxable_income_target is not None:
                                if (
                                    self._forecast_dividend_capacity(
                                        corp,
                                        on,
                                        debits,
                                        redeem_investments=source.redeem_investments,
                                        up_to_available=source.up_to_available,
                                    )
                                    > 0
                                ):
                                    total = max(total, source.taxable_income_target)
                            else:
                                div_key = (corp, year)
                                paid = dividends.get(div_key, corp.calendar_dividends_paid.get(year, Decimal(0)))
                                amount = (
                                    max(Decimal(0), source.amount - paid)
                                    if source.year_to_date_target
                                    else source.amount
                                )
                                if source.up_to_available:
                                    amount = min(
                                        amount,
                                        self._forecast_dividend_capacity(
                                            corp,
                                            on,
                                            debits,
                                            redeem_investments=source.redeem_investments,
                                            up_to_available=True,
                                        ),
                                    )
                                dividends[div_key] = paid + amount
                                debits[corp] += amount
                                if in_window:
                                    window_debits[corp] += amount
                rate_key = ("funding-rates", year, marginal, person, ordinary, total)
                if rate_key not in self.rate_cache:
                    self.rate_cache[rate_key] = tax.forecast_funding_rates(year, ordinary, total, marginal)
                quote = self.rate_cache[rate_key]
                if year == self.when.year or quote.ordinary - quote.planned_ordinary > rates.ordinary - rates.planned_ordinary:
                    rates = quote

        available = 0.0
        for capacity, cost in unit.funding_quotes(self.when, rates, debits=window_debits):
            # Scores and costs are percentages. Compare at one basis point without
            # rounding each side independently or mistaking a tie for a saving.
            if score - cost < 0.01 - 1e-10:
                break
            available += capacity
        return available

    def _schedule_flows(self, schedule, tax, cache, schedule_cache):
        payrolls = {}
        person = self.person
        for index in range(self.start + 1, self.end + 1):
            year, month = _period(index)
            entries = _month_flows(schedule, year, month, person, schedule_cache)
            if not entries:
                continue
            step = 1 / (2 * (len(entries) + 1))
            for position, (day, action, source) in enumerate(entries, 1):
                # A fractional slot preserves schedule order across fixed and dynamic flows.
                slot = day + position * step
                if action == "benefit":
                    actor, on = source
                    self.flows[index].append((slot, -actor.forecast_cash(on)))
                elif action == "cash_reserve":
                    self.flows[index].append((day - 0.5, -source.balance))
                elif action == "bill":
                    post_step, amount = source
                    bill_index = index + post_step
                    if bill_index <= self.end:
                        self._outflow(bill_index, 32, amount)
                elif action in _CHANGE_ACTIONS:
                    self.changes[index].append((slot, day, source))
                    self.dynamic_housing |= action in _HOUSING_ACTIONS
                    if (
                        action in ("repay_bridge", "pay_mortgage_at_maturity")
                        or action == "renew_mortgage"
                        and (source.principal_paydown or source.target_principal is not None)
                    ):
                        self.dynamic_deadlines.append(index)
                elif action == "corporate_payroll" and tax is not None:
                    corp = self.items[source.corporation]
                    pay = self._payroll_result(tax, corp, year, source, payrolls)
                    self.flows[index].append((slot, -float(pay.net)))
                elif action in _CASH_ACTIONS:
                    self._scheduled_cash_event(source, index, slot, year)

    def _outflow(self, index, day, amount):
        if amount:
            self.flows[index].append((day, float(amount)))
            self.anchors.append((index, day))

    def _scheduled_cash_event(self, source, index, day, year):
        action = getattr(source, "action", None)
        if action in ("rrsp_contribute", "contribute", "charitable_gift", "reserve_cash"):
            amount = source.amount
            if action == "rrsp_contribute":
                account = self.items.get(source.account)
                bank = self.items.get(source.bank)
                room = getattr(bank.owner, "rrsp_room", None) if bank is not None else None
                if amount is None and account is not None and room is not None:
                    amount = room.forecast_contribution(source.deduction_year, year, source.room_fraction)
                self.rrsp[source.deduction_year] += float(amount or 0)
            self._outflow(index, day, amount)
            if action == "reserve_cash" and self.in_window(source.release_on):
                # The principal becomes spendable again. Ignore interest and any funding cap.
                release = source.release_on
                self.flows[month_index(release.year, release.month)].append((release.day - 0.5, -float(amount)))
        elif action == "convert_currency" and source.direction == "buy_foreign":
            self._outflow(index, day, money(source.units * source.cad_rate))
        elif action == "exercise_private_options" and isinstance(self.items.get(source.bank), BankAccount):
            grant = self.items.get(source.grant)
            if grant is not None:
                strike = money(source.quantity * grant.strike_price * (source.funding_fx or source.tax_fx))
                self._outflow(index, day, strike + source.income_tax_withheld + source.payroll_withheld)
