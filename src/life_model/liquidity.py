"""Read-only scheduled cash forecast for an allocator's spendable bank cash."""

from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from heapq import merge
from itertools import takewhile
from typing import NamedTuple

from .account.bank import BankAccount
from .account.cash_reserve import CashReserve
from .account.private_shares import ShareSaleReceivable
from .canada.land_transfer import residential_land_transfer_tax
from .canada.payroll import YearToDate, monthly_pay
from .canada.pensions import CanadianPension
from .canada.rental_property import OntarioRental
from .cash_funding import FundingRates
from .debt.terms import amortizing_payment, mortgage_rate_on_monthly_basis
from .model import month_index, round_money
from .tax.ontario import money
from .tax.payments import SETTLEMENT_MONTH
from .work.job import _month


@dataclass(frozen=True, kw_only=True)
class CashAllocationLiquidity:
    """Protect cash needed through dated bills in the next lookahead_months months."""

    lookahead_months: int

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


def _bought_home(event, down_payment):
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
        balance = price - down_payment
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


class _TaxableReceipt(NamedTuple):
    cash: float
    income: float
    year: int
    kind: str = "ordinary"


class _ReceiptTaxes:
    """Withhold an estimate for unbooked tax as taxable cash arrives in the projection."""

    def __init__(self, forecast):
        self.forecast = forecast
        self.unit = None
        self.non_ontario_income = defaultdict(lambda: defaultdict(float))
        self.estimates = {}

    def net(self, receipt):
        from .people.tax_unit import TaxUnit
        from .tax.ontario_policy import OntarioTaxInputs

        if receipt.income <= 0:
            return receipt.cash
        if self.unit is None:
            self.unit = TaxUnit.for_member(self.forecast.person)
        tax = self.forecast.tax
        year = receipt.year
        if tax is None:
            amounts = self.non_ontario_income[year]
            key = "additional_preferential" if receipt.kind == "gain" else "additional_income"
            prior = self.unit.get_income_taxes_due(**amounts).total
            amounts[key] += receipt.income
            charge = self.unit.get_income_taxes_due(**amounts).total - prior
        else:
            deduction = tax.rrsp_deductions.get(year, Decimal(0)) + Decimal(str(self.forecast.rrsp[year]))
            if year not in self.estimates:
                if year == self.forecast.when.year:
                    inputs = tax._tax_inputs(self.unit)
                else:
                    zero = Decimal(0)
                    inputs = OntarioTaxInputs(
                        zero,
                        tax.owner.age_in(year),
                        zero,
                        zero,
                        zero,
                        zero,
                        zero,
                        zero,
                        tax.rate_year(year),
                        projected_rates=tax.income_tax_rates(year),
                    )
                self.estimates[year] = inputs, inputs.calculate(deduction).total
            inputs, prior = self.estimates[year]
            income = Decimal(str(receipt.income))
            if receipt.kind == "dividend":
                trial = replace(inputs, noneligible_dividends=inputs.noneligible_dividends + income)
            elif receipt.kind == "gain":
                trial = replace(
                    inputs, income=inputs.income + income / 2, net_capital_gain=inputs.net_capital_gain + income
                )
            else:
                trial = replace(inputs, income=inputs.income + income)
            now = trial.calculate(deduction).total
            self.estimates[year] = trial, now
            charge = float(now - prior)
        return max(0.0, receipt.cash - max(0.0, charge))


class _CashClosing(NamedTuple):
    payment: float
    retained: float

    def required_before(self, required_after: float) -> float:
        return self.payment + max(self.retained, required_after)


class _BridgedPayoff(NamedTuple):
    cash_due: float
    credit: float
    cash_floor: float
    line: object

    def required_before(self, required_after: float) -> float:
        # Any cash above the event's floor pays the mortgage before the bridge funds the gap.
        # To retain more than the floor after payoff, fund the entire unreplaced balance in cash.
        if required_after > self.cash_floor:
            return self.cash_due + required_after
        return max(0.0, self.cash_due + self.cash_floor - self.credit)


_HOUSING_ACTIONS = {
    "buy_home",
    "renew_mortgage",
    "pay_mortgage_at_maturity",
    "repay_bridge",
    "draw_bridge",
    "record_home_valuation",
    "convert_home_to_ontario_rental",
    "sell_home",
}
_CHANGE_ACTIONS = _HOUSING_ACTIONS | {"change_spending", "retire", "change_job"}
_EXPENSE_ACTIONS = {"one_time_expense", "recurring_expense"}
_CASH_ACTIONS = {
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
}


def _month_flows(schedule, year, month, person, cache):
    """Compile schedule inputs once per month, invalidated when its queued events change."""
    queued = schedule.events_in_month(year, month)
    key = (person, year, month)
    cached = cache.get(key)
    if cached is not None and cached[0] is queued:
        return cached[1]
    flows = []
    person_id = getattr(person, "spec_id", None)
    add_expense = person.spending.add_expense
    for occurrence in sorted(queued, key=lambda e: (e.day or 1, e.stage != "pre_step", e.stage == "post_step")):
        source = getattr(occurrence, "spec_source", None)
        actor = getattr(occurrence.event, "__self__", None)
        sale = getattr(occurrence, "share_sale_settlement", None)
        day = occurrence.day or 1
        if sale is not None and sale.person == person_id:
            flows.append((day, "settle_share_sale", sale))
        elif isinstance(actor, (CanadianPension, CashReserve, ShareSaleReceivable)) and actor.owner is person:
            flows.append((day, type(actor), actor))
        elif source is not None and getattr(source, "person", None) == person_id:
            action = getattr(source, "action", None)
            if action in _EXPENSE_ACTIONS:
                amount = source.amount if action == "one_time_expense" else source.amount_annual
                flows.append((day, "bill", (occurrence.stage == "post_step", amount)))
            elif action in _CHANGE_ACTIONS or action in _CASH_ACTIONS:
                flows.append((day, action, source))
        elif source is None and occurrence.event == add_expense and occurrence.event_args:
            flows.append((day, "bill", (occurrence.stage == "post_step", occurrence.event_args[0])))
    result = tuple(flows)
    cache[key] = queued, result
    return result


def _closing_terms(event, on):
    funding = event.cash_funding
    price = Decimal(str(event.home.purchase_price))
    costs = Decimal(str(funding.closing_costs))
    if funding.land_transfer_tax is not None:
        costs += residential_land_transfer_tax(price, on=on, jurisdiction=funding.land_transfer_tax)
    down = max(funding.minimum_down_payment, event.home.purchase_price - funding.mortgage_limit)
    return down, float(costs)


@dataclass
class _ProjectedHome:
    value: float
    operating_cost: float
    mortgage: _Mortgage | None
    rental: OntarioRental | None = None
    valuation_anchor: date | None = None
    growth_rate: float | None = None
    basis: float = 0.0

    def rental_cost(self, year):
        if self.rental is None:
            return 0.0
        rent, costs = self.rental.month_amounts(year)
        return float(costs - rent)


@dataclass
class _ProjectedBridge:
    line: object
    changes: list

    def draw(self, on, amount):
        self.changes.append((on, amount))

    @property
    def credit(self):
        used = sum(max(0.0, amount) for _, amount in self.changes)
        return max(0.0, self.line.get_available_credit() - used)

    def interest(self, first, until):
        return sum(
            amount * self.line.rate_pct * max(0, (until - max(on, first)).days) / 36500 for on, amount in self.changes
        )

    def payoff(self, on, *, sale=False):
        monthly = getattr(self.line, "interest_mode", None) == "monthly_interest"
        first = on.replace(day=1) if monthly else date.min
        extra = sum(amount for _, amount in self.changes) + self.interest(first, on)
        booked = self.line.sale_payoff_amount(on) if sale else self.line.forecast_payoff_amount(on)
        return max(0.0, booked + round_money(extra))


class _Housing:
    def __init__(self, person, housing, debts, *, horizon, dynamic):
        self.housing = housing
        self.debts = dict(debts or {})
        self.monthly_costs = {}
        bank = person.primary_bank_account
        self.can_draw = bank is not None and not bank.reserve
        self.bridges = {}
        self.bridge_releases = defaultdict(list)
        self.selling_cost_pct = person.model.config.housing.selling_cost_percent
        self.economy = person.model.economy
        self.homes = {}
        self.rental_costs = {}
        mortgages = []
        for home in person.homes:
            if home.sold:
                continue
            key = getattr(home, "spec_id", None) or id(home)
            operating = sum(
                home.year_payment.get(kind, 0.0)
                for kind in ("property_tax", "home_insurance", "maintenance", "improvements", "hoa", "pmi")
            )
            self.housing -= operating + home.year_payment.get("rental_operating_cost", 0.0)
            mortgage = home.mortgage
            projected_mortgage = None
            if mortgage is not None:
                self.housing -= home.year_payment.get("mortgage", 0.0)
                projected_mortgage = _Mortgage(
                    mortgage.principal,
                    mortgage.rate_pct,
                    mortgage.remaining_months,
                    mortgage.monthly_payment + mortgage.extra_principal_monthly,
                )
                mortgages.append(projected_mortgage)
            self.homes[key] = _ProjectedHome(
                home.home_value,
                operating,
                projected_mortgage,
                home.ontario_rental,
                home._appreciation_anchor,
                home._value_yearly_increase_override,
                home.cost_basis + home.total_improvements,
            )

        self.sale_month_cost = 0.0
        self.flat_home_cost = None
        if not dynamic and all(m.balance >= horizon * m.payment for m in mortgages):
            self.flat_home_cost = sum(h.operating_cost for h in self.homes.values()) + sum(m.payment for m in mortgages)

    def appreciate(self, year):
        if not self.homes:
            return
        expected = self.economy.expected_rate("home_appreciation", year)
        end = date(year, 12, 31)
        first = date(year, 1, 1)
        days = (date(year + 1, 1, 1) - first).days
        for home in self.homes.values():
            anchor = home.valuation_anchor
            fraction = (end - anchor).days / days if anchor is not None and first < anchor <= end else 1
            rate = home.growth_rate if home.growth_rate is not None else expected
            multiplier = 1 + rate / 100
            home.value *= min(1.0, multiplier**fraction if multiplier > 0 else 0.0)

    def monthly_cost(self, year, month):
        if year not in self.rental_costs:
            self.rental_costs[year] = sum(home.rental_cost(year) for home in self.homes.values())
        days = monthrange(year, month)[1] if self.debts else 0
        if self.flat_home_cost is not None:
            key = (year, days)
            if key not in self.monthly_costs:
                self.monthly_costs[key] = (
                    self.housing + self.flat_home_cost + self.rental_costs[year] + self.debt_cost(days)
                )
            return self.monthly_costs[key]
        cost = self.housing + self.sale_month_cost + self.debt_cost(days) + self.rental_costs[year]
        if self.bridges:
            first = date(year, month, 1)
            until = first + timedelta(days=monthrange(year, month)[1])
            cost += sum(
                bridge.interest(first, until)
                for bridge in self.bridges.values()
                if bridge.line in self.debts and bridge.line.interest_mode == "monthly_interest"
            )
        for home in self.homes.values():
            cost += home.operating_cost
            if home.mortgage is not None:
                cost += home.mortgage.service()
        return cost

    def debt_cost(self, days):
        return sum(debt.forecast_monthly_payment(paid, days=days) for debt, paid in self.debts.items())

    def bridge(self, line):
        if line not in self.bridges:
            self.bridges[line] = _ProjectedBridge(line, [])
        return self.bridges[line]

    def apply(self, source, items, on, key, *, down_payment=None):
        action = source.action
        if action == "buy_home":
            key = source.home.id or id(source)
            operating, mortgage = _bought_home(source, down_payment)
            growth = source.home.value_growth_pct
            self.homes[key] = _ProjectedHome(
                source.home.current_value or source.home.purchase_price,
                operating,
                mortgage,
                valuation_anchor=on,
                growth_rate=growth if isinstance(growth, (int, float)) else None,
                basis=source.home.cost_basis if source.home.cost_basis is not None else source.home.purchase_price,
            )
            return 0.0
        if action in ("draw_bridge", "repay_bridge"):
            line = items.get(source.bridge)
            if line is None:
                return 0.0
            bridge = self.bridge(line)
            if action == "draw_bridge":
                amount = min(bridge.credit, source.amount)
                bridge.draw(on, amount)
                self.debts.setdefault(line, 0)
                return -amount
            payoff = bridge.payoff(on)
            payment = payoff if source.amount is None else min(payoff, source.amount)
            bridge.draw(on, -payment)
            if payment == payoff:
                self.debts.pop(line, None)
                self.bridge_releases[line].append(key)
            return payment
        projected = self.homes.get(source.home)
        if projected is None:
            return 0.0
        mortgage = projected.mortgage
        if action in ("record_home_valuation", "convert_home_to_ontario_rental"):
            projected.value = float(source.market_value)
            projected.valuation_anchor = on
            if action == "convert_home_to_ontario_rental":
                projected.basis = projected.value
                projected.rental = OntarioRental(
                    on,
                    source.monthly_rent,
                    source.monthly_operating_cost,
                    source.eligible_interest_fraction,
                    source.annual_index_pct,
                )
                if source.annual_value_growth_pct is not None:
                    projected.growth_rate = source.annual_value_growth_pct
                self.rental_costs.clear()
        elif action == "sell_home":
            del self.homes[source.home]
            self.rental_costs.clear()
            last_day = on.day == monthrange(on.year, on.month)[1]
            if source.canadian_rental_sale and last_day:
                self.sale_month_cost += projected.operating_cost + projected.rental_cost(on.year)
                if mortgage is not None:
                    self.sale_month_cost += mortgage.service()
            home = items.get(source.home)
            secured = 0.0
            if home is not None:
                for line in home.person.home_equity_lines:
                    if line.home is home:
                        secured += self.bridge(line).payoff(on, sale=True)
                        self.debts.pop(line, None)
                        self.bridge_releases[line].append(key)
            rate = self.selling_cost_pct if source.selling_cost_pct is None else source.selling_cost_pct
            after_costs = projected.value * (1 - rate / 100) - float(source.selling_cost_fixed)
            net = after_costs - secured - (mortgage.balance if mortgage is not None else 0.0)
            if net > 0 and not source.canadian_principal_residence:
                exclusion = (
                    home.section_121_exclusion() if home is not None and not source.canadian_rental_sale else 0.0
                )
                gain = max(0.0, after_costs - projected.basis - exclusion)
                return _TaxableReceipt(net, gain, on.year, "gain")
            return -net
        elif action == "renew_mortgage":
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
            projected.mortgage = None
            if mortgage is None or mortgage.balance <= 0:
                return 0.0
            principal = mortgage.balance
            replacement = items.get(source.replace_with)
            replaced = 0.0
            if replacement is not None:
                limit = principal if source.replace_principal is None else source.replace_principal
                replaced = min(principal, limit, self.bridge(replacement).credit)
                self.bridge(replacement).draw(on, replaced)
                self.debts.setdefault(replacement, 0)
            payoff = round_money(principal - replaced) + source.interest_due
            bridge = items.get(source.bridge)
            if bridge is not None and self.can_draw:
                projected_bridge = self.bridge(bridge)
                credit = projected_bridge.credit
                if credit > 0:
                    projected_bridge.draw(on, min(credit, payoff))
                    self.debts.setdefault(bridge, 0)
                    return _BridgedPayoff(payoff, credit, source.cash_floor, bridge)
            return payoff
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
        schedule_cache,
        deduction_years,
    ):
        self.start = month_index(when.year, when.month)
        horizon = month_index(person.model.end_year, 12)
        self.end = min(self.start + lookahead, horizon)
        # An existing RRSP earmark is a commitment even when its payment falls beyond
        # the rolling window. Protect it through the scheduled use of those funds.
        if deduction_years:
            through = min(horizon, month_index(max(deduction_years) + 1, 12))
            for index in range(self.end + 1, through + 1):
                if any(
                    action == "rrsp_contribute" and source.deduction_year in deduction_years
                    for _, action, source in _month_flows(schedule, *_period(index), person, schedule_cache)
                ):
                    self.end = index
        self.person = person
        self.when = when
        self.housing = housing, debts
        self.flows = defaultdict(list)
        self.anchors = []
        self.bank_bills = []
        self.closings = {}
        self.closing_earmarks = defaultdict(float)
        self.waterfall_cash = None
        self.corporate_debits = defaultdict(Decimal)
        self.priced_quotes = None
        self.schedule = schedule
        self.schedule_cache = schedule_cache
        self.rate_cache = cache
        self.dynamic_deadlines = []
        self.changes = defaultdict(list)
        self.rrsp = defaultdict(float)
        self.plans = [p for p in person.contribution_plans if p.source == "bank"]
        self.period_flows = []
        self.projected_through = self.start
        self.projection = None
        self.has_cash_checkpoint = False
        self.dynamic_housing = False
        self.has_sale = False
        self.items = getattr(getattr(person.model, "household", None), "items", {})
        tax = getattr(person.model, "income_tax_policy", None)
        tax = tax if getattr(tax, "owner", None) is person else None
        self.tax = tax
        self._schedule_flows(schedule, tax, cache, schedule_cache)
        if tax is not None:
            for entry in tax.tax_settlements():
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
        self.projected_housing = housing
        if self.has_sale and self.when.month == 12 and person.model.current_stage != "on_year_end":
            housing.appreciate(self.when.year)
        jobs = {
            getattr(job, "spec_id", None) or id(job): _JobPay.current(job) for job in person.jobs if not job.retired
        }
        retires = person.get_period_at_age(person.retirement_age)
        scheduled_retirement = (
            min(
                (
                    _period(index + 1)
                    for index, changes in self.changes.items()
                    if any(source.action == "retire" for _, _, source in changes)
                ),
                default=None,
            )
            if person.pensions
            else None
        )
        pensions = []
        for pension in person.pensions:
            if pension.paid_out or not pension.is_vested or pension.lump_sum:
                continue
            start = person.get_period_at_age(pension.start_age) if pension.start_age is not None else retires
            factor = pension.commencement_factor
            if factor is None:
                if pension.start_age is None and scheduled_retirement is not None:
                    start = min(start, scheduled_retirement)
                start_age = (month_index(*start) - month_index(person.birth_year, person.birth_month)) / 12
                factor = (
                    1.0
                    if pension.is_survivor_stream
                    else (pension.early_retirement_factor(start_age) * pension.survivor_factor())
                )
            else:
                start = (self.when.year, self.when.month)
            pensions.append((start, pension.benefit_amount * factor / 12))

        contributed = {}
        taxes = _ReceiptTaxes(self)
        base_spending = spending.month_base()
        category_costs = {
            year: sum(line.annual_amount / 12 for line in spending.categories.values() if line.active(year))
            for year in range(self.when.year, _period(self.end)[0] + 1)
        }
        for index in range(self.start + 1, self.end + 1):
            period = _period(index)
            year, month = period
            gross, net = _wages(jobs, retires, period) if jobs else (0.0, 0.0)
            housing.sale_month_cost = 0.0
            pension_cash = sum(amount for start, amount in pensions if period >= start)
            flows = list(self.flows.get(index, ()))
            if net or pension_cash:
                pension_net = taxes.net(_TaxableReceipt(pension_cash, pension_cash, year)) if pension_cash else 0.0
                flows.append((0, -net - pension_net))
            stopped = {}
            jobs_changed = False
            same_day_sale = 0.0
            change_day = None
            changes = self.changes.get(index, ())
            receipts = sorted((slot, amount) for slot, amount in flows if isinstance(amount, _TaxableReceipt))
            if receipts:
                flows = [(slot, amount) for slot, amount in flows if not isinstance(amount, _TaxableReceipt)]
                changes = merge(
                    changes, ((slot, int(slot), receipt) for slot, receipt in receipts), key=lambda entry: entry[0]
                )
            for slot, day, source in changes:
                if isinstance(source, _TaxableReceipt):
                    flows.append((slot, -taxes.net(source)))
                    continue
                if change_day != day:
                    same_day_sale = 0.0
                    change_day = day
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
                    on = date(year, month, day)
                    if action == "buy_home" and source.cash_funding is not None:
                        down, costs, retained = self.closings[source.home.id or id(source)]
                        funding = source.cash_funding
                        from_sale = max(0.0, same_day_sale - costs - retained)
                        extra = min(from_sale, from_sale * funding.down_payment_fraction + funding.extra_down_payment)
                        down = min(source.home.purchase_price, max(down, extra))
                        housing.apply(source, self.items, on, (index, slot), down_payment=down)
                        amount = _CashClosing(down + costs, retained)
                        same_day_sale = max(0.0, same_day_sale - amount.payment)
                    else:
                        amount = housing.apply(source, self.items, on, (index, slot))
                    if isinstance(amount, _TaxableReceipt):
                        amount = -taxes.net(amount)
                    if action == "sell_home":
                        same_day_sale += max(0.0, -amount)
                    if amount:
                        flows.append((slot, amount))
                        if action not in ("sell_home", "draw_bridge") or amount > 0:
                            self._anchor(index, slot, bank_only=action != "sell_home")
                            self.has_cash_checkpoint |= isinstance(amount, (_BridgedPayoff, _CashClosing))
            if jobs_changed:
                gross_end, net_end = _wages(stopped | jobs, retires, period)
                flows.append((31.5, net - net_end))
                gross = gross_end
            contributions = sum(_plan_amounts(self.plans, year, month, gross, contributed)) if self.plans else 0.0
            if contributions > 0:
                self._anchor(index, 32, bank_only=True)
            flows.append((32, base_spending + category_costs[year] + housing.monthly_cost(year, month) + contributions))
            if len(flows) > 1:
                flows.sort(key=lambda flow: flow[0])
            if self.has_sale and month == 12:
                housing.appreciate(year)
            yield [((index, day), amount) for day, amount in flows]

    def _funding_quotes(self, rates, *, include_reserves=True):
        from .people.tax_unit import TaxUnit

        unit = TaxUnit.for_member(self.person)
        return tuple(unit.funding_quotes(self.when, rates, self.corporate_debits, include_reserves=include_reserves))

    def _replacement_capacity(self, score, marginal):
        if self.priced_quotes is None:
            if self.tax is None:
                from .people.tax_unit import TaxUnit

                unit = TaxUnit.for_member(self.person)
                taxes = unit.get_income_taxes_due().total
                ordinary = (unit.get_income_taxes_due(additional_income=100).total - taxes) / 100
                gains = (unit.get_income_taxes_due(additional_preferential=100).total - taxes) / 100
                rates = FundingRates(ordinary, ordinary, gains)
            else:
                forecasts = []
                for year in range(self.when.year, _period(self.end)[0] + 1):
                    key = ("funding-rates", year, marginal, self.person)
                    # Reuse tax quotes only when the pending targets that define them are the same.
                    ordinary = total = Decimal(0)
                    first = self.when.month + 1 if year == self.when.year else 1
                    for month in range(first, 13):
                        entries = _month_flows(self.schedule, year, month, self.person, self.schedule_cache)
                        for _, action, source in entries:
                            if action == "withdraw_registered":
                                ordinary = max(ordinary, source.taxable_income_target or 0)
                            elif action == "corporate_pay_dividend":
                                total = max(total, source.taxable_income_target or 0)
                    if ordinary or total:
                        key += ordinary, total
                        if key not in self.rate_cache:
                            self.rate_cache[key] = self.tax.forecast_funding_rates(year, ordinary, total, marginal)
                        forecasts.append(self.rate_cache[key])
                rates = max(
                    forecasts,
                    key=lambda r: r.ordinary,
                    default=self.tax.forecast_funding_rates(
                        self.when.year,
                        Decimal(0),
                        Decimal(0),
                        marginal,
                    ),
                )
            self.priced_quotes = self._funding_quotes(rates)
        available = 0.0
        for capacity, cost in self.priced_quotes:
            # Rates are reported and compared at one basis point of annual precision.
            if round(score, 2) <= round(cost, 2):
                break
            available += capacity
        return available

    def reserve(self, earmarks, *, draft_payable_on=None, target_rate=None, marginal=0.0):
        """Peak net outflow through the last bill, including cash used at each earmark deadline."""
        overlays = []
        beyond_window = 0.0
        covered = self.rrsp.copy()
        closing_overlap = self.closing_earmarks.copy()
        for until, amount, deduction_year in sorted(earmarks, key=lambda earmark: earmark.until):
            if deduction_year is not None:
                overlap = min(amount, covered[deduction_year])
                amount -= overlap
                covered[deduction_year] -= overlap
            else:
                overlap = min(amount, closing_overlap[until])
                amount -= overlap
                closing_overlap[until] -= overlap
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
        if target_rate is not None:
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
        last_bank_bill = max((*self.bank_bills, *(key for key, _ in overlays)), default=(self.start, 0))
        fallback = 0.0
        if last > last_bank_bill:
            if target_rate is not None:
                fallback = self._replacement_capacity(target_rate, marginal)
            else:
                if self.waterfall_cash is None:
                    rates = FundingRates(
                        registered_withholding=getattr(self.tax, "estimate_registered_withholding", False)
                    )
                    self.waterfall_cash = sum(
                        capacity for capacity, _ in self._funding_quotes(rates, include_reserves=False)
                    )
                fallback = self.waterfall_cash
        if self.has_cash_checkpoint or fallback:
            # Cash is spent first through a bank-only bill. Only the subsequent bills can
            # be covered by drawing the waterfall when bank cash reaches zero.
            required = 0.0
            for key, amount in reversed(list(takewhile(lambda flow: flow[0] <= last, flows))):
                if fallback and key <= last_bank_bill:
                    required = max(0.0, required - fallback)
                    fallback = 0.0
                if isinstance(amount, _BridgedPayoff):
                    releases = self.projected_housing.bridge_releases[amount.line]
                    release = next((release for release in releases if key < release <= last), None)
                    if release is not None and not any(
                        key < bill < release for bill in (*self.bank_bills, *(deadline for deadline, _ in overlays))
                    ):
                        # Before a linked sale or payoff, extra cash used at maturity reduces the
                        # secured debt by the same amount. Count that cash only once.
                        required = max(
                            amount.required_before(0.0), required + max(0.0, amount.cash_due - amount.credit)
                        )
                    else:
                        required = amount.required_before(required)
                elif isinstance(amount, _CashClosing):
                    required = amount.required_before(required)
                else:
                    required = max(0.0, required + amount)
            return beyond_window + max(0.0, required - fallback)
        net = peak = 0.0
        for key, amount in flows:
            if key > last:
                break
            net += amount
            peak = max(peak, net)
        return beyond_window + peak

    def _schedule_flows(self, schedule, tax, cache, schedule_cache):
        payrolls = {}
        dividends = {}
        corporate_debits = self.corporate_debits
        person = self.person
        for index in range(self.start + 1, self.end + 1):
            year, month = _period(index)
            entries = _month_flows(schedule, year, month, person, schedule_cache)
            for position, (day, action, source) in enumerate(entries, 1):
                # A half-day slot preserves the schedule's order across fixed and dynamic flows.
                slot = day + position / (2 * (len(entries) + 1))
                if action is CanadianPension and tax is not None:
                    # Increases at age 75 can start partway through the calendar year.
                    after_75 = (year, month) > (person.birth_year + 75, person.birth_month)
                    key = (source, year, after_75)
                    if key not in cache:
                        cache[key] = float(
                            source.monthly_payment(date(year, month, day), rate_year=tax.rate_year(year))
                            - source.monthly_withholding
                        )
                    self.flows[index].append((slot, -cache[key]))
                elif action is CashReserve:
                    self.flows[index].append((day - 0.5, -source.balance))
                elif action is ShareSaleReceivable and not source.settled and isinstance(source.bank, BankAccount):
                    self.flows[index].append((slot, -float(money(source.foreign_net * source.settlement_fx))))
                elif action == "settle_share_sale" and isinstance(self.items.get(source.bank), BankAccount):
                    net = money(source.quantity * source.price) - source.fees
                    cash = float(money(net * source.settlement_fx))
                    disposition_year = source.at.year
                    holding = self.items.get(source.holding)
                    if (
                        holding is not None
                        and holding.pool.quantity
                        and (disposition_year, source.id) not in tax.dispositions
                    ):
                        basis = holding.pool.cad_basis * source.quantity / holding.pool.quantity
                        gain = max(0.0, float(net * source.disposition_fx - basis))
                        self.flows[index].append((slot, _TaxableReceipt(cash, gain, disposition_year, "gain")))
                    else:
                        self.flows[index].append((slot, -cash))
                elif action == "bill":
                    post_step, amount = source
                    if index + post_step <= self.end:
                        self._outflow(index + post_step, 32, amount, bank_only=False)
                elif action in _CHANGE_ACTIONS:
                    self.changes[index].append((slot, day, source))
                    self.dynamic_housing |= action in _HOUSING_ACTIONS
                    self.has_sale |= action == "sell_home"
                    if action == "buy_home" and source.cash_funding is not None:
                        on = date(year, month, day)
                        down, costs = _closing_terms(source, on)
                        # The allocator's ordinary floor is held separately from this forecast.
                        retained = max(0.0, source.cash_funding.cash_floor - person.cash_allocation.cash_floor)
                        self.closings[source.home.id or id(source)] = down, costs, retained
                        self.closing_earmarks[on - timedelta(days=1)] += down + costs + retained
                    if (
                        action in ("repay_bridge", "pay_mortgage_at_maturity", "sell_home")
                        or action == "buy_home"
                        and source.cash_funding is not None
                        or action == "renew_mortgage"
                        and (source.principal_paydown or source.target_principal is not None)
                    ):
                        self.dynamic_deadlines.append(index)
                elif action == "corporate_payroll" and tax is not None:
                    corp = self.items[source.corporation]
                    payroll_key = (corp, year)
                    prior = payrolls.get(payroll_key, corp.payroll_ytd.get(year)) or YearToDate()
                    key = (payroll_key, source.id, source.gross, source.withholding, source.ei_insurable, prior)
                    if key not in cache:
                        rate_key = (tax, year)
                        if rate_key not in cache:
                            cache[rate_key] = tax.payroll_rates(year)
                        cache[key] = monthly_pay(
                            source.gross,
                            source.withholding,
                            prior,
                            year=tax.payroll_rate_year(year),
                            rates=cache[rate_key],
                            ei_insurable=source.ei_insurable,
                        )
                    pay, payrolls[payroll_key] = cache[key]
                    corporate_debits[corp] += pay.employer_cost
                    self.flows[index].append((slot, -float(pay.net)))
                elif action in ("corporate_charitable_gift", "corporate_operating_cash"):
                    corp = self.items[source.corporation]
                    corporate_debits[corp] += (
                        source.amount if action == "corporate_charitable_gift" else max(Decimal(0), -source.amount)
                    )
                elif action == "corporate_pay_dividend" and tax is not None:
                    if source.taxable_income_target is not None:
                        continue
                    corp = self.items[source.corporation]
                    key = (corp, year)
                    paid = dividends.get(key, corp.calendar_dividends_paid.get(year, Decimal(0)))
                    amount = max(Decimal(0), source.amount - paid) if source.year_to_date_target else source.amount
                    if source.up_to_available:
                        on = date(year, month, day)
                        available = corp.forecast_dividend_capacity(
                            on, self.when, corporate_debits[corp], redeem_investments=source.redeem_investments
                        )
                        floor = person.withdrawal_floors.get("corporate_dividend", 0.0)
                        if floor and corp.allows_shortfall_dividends(on):
                            combined = sum(
                                other.forecast_dividend_capacity(on, self.when, corporate_debits[other])
                                for other in person.model.agents_by_type[type(corp)]
                                if other.shareholder is person and other.allows_shortfall_dividends(on)
                            )
                            available = min(available, max(Decimal(0), combined - Decimal(str(floor))))
                        amount = min(amount, available)
                    dividends[key] = paid + amount
                    corporate_debits[corp] += amount
                    self.flows[index].append((slot, _TaxableReceipt(float(amount), float(amount), year, "dividend")))
                elif action in _CASH_ACTIONS:
                    self._scheduled_cash_event(source, index, slot, year)

    def _anchor(self, index, day, *, bank_only):
        self.anchors.append((index, day))
        if bank_only:
            self.bank_bills.append((index, day))

    def _outflow(self, index, day, amount, *, bank_only=True):
        if amount:
            self.flows[index].append((day, float(amount)))
            self._anchor(index, day, bank_only=bank_only)

    def _scheduled_cash_event(self, source, index, day, year):
        action = getattr(source, "action", None)
        if action in ("rrsp_contribute", "contribute", "charitable_gift", "reserve_cash"):
            amount = source.amount
            if action == "rrsp_contribute":
                account = self.items.get(source.account)
                if amount is None and account is not None and account.room is not None:
                    amount = account.room.forecast_contribution(source.deduction_year, year, source.room_fraction)
                self.rrsp[source.deduction_year] += float(amount or 0)
            self._outflow(index, day, amount, bank_only=action != "charitable_gift")
            if action == "reserve_cash" and self.in_window(source.release_on):
                # The principal becomes spendable again. Ignore interest and any funding cap.
                release = source.release_on
                self.flows[month_index(release.year, release.month)].append((release.day - 0.5, -float(amount)))
        elif action == "convert_currency":
            cash = money(source.units * source.cad_rate)
            if source.direction == "buy_foreign":
                self._outflow(index, day, cash)
            elif isinstance(bank := self.items.get(source.bank), BankAccount) and not bank.reserve:
                self.flows[index].append((day, -float(cash)))
        elif action == "exercise_private_options" and isinstance(self.items.get(source.bank), BankAccount):
            grant = self.items.get(source.grant)
            if grant is not None:
                strike = money(source.quantity * grant.strike_price * (source.funding_fx or source.tax_fx))
                self._outflow(index, day, strike + source.income_tax_withheld + source.payroll_withheld)
