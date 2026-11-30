"""Read-only scheduled cash forecast for an allocator's spendable bank cash."""

from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass

from .canada.payroll import YearToDate, monthly_pay
from .canada.pensions import CanadianPension
from .model import month_index
from .tax.payments import SETTLEMENT_MONTH


@dataclass(frozen=True, kw_only=True)
class CashAllocationLiquidity:
    """Protect cash needed through dated bills in the next lookahead_months months."""

    lookahead_months: int

    def __post_init__(self):
        if type(self.lookahead_months) is not int or self.lookahead_months < 1:
            raise ValueError("Liquidity lookahead_months must be a positive integer")


def _period(index: int) -> tuple[int, int]:
    year, month = divmod(index, 12)
    return year, month + 1


def _wages(jobs, retires, year, month):
    """Current regular take-home ratio applied to the base pay of jobs scheduled for this month."""
    gross = net = 0.0
    period = (year, month)
    for job in jobs:
        if job.retired or period >= retires or (job.start and period < job.start) or (job.end and period > job.end):
            continue
        if job.kind == "self_employed":
            net += (job.salary.base - job._expenses_now()) / 12
            continue
        base = job.salary.base / 12
        pay = job._booked_this_month()
        gross += base
        ratio = (
            max(0.0, 1 - (pay.elective + pay.after_tax + pay.wage_exclusions + pay.withheld) / pay.gross)
            if pay is not None and pay.gross
            else 1.0
        )
        net += base * ratio
    return gross, net


def _plan_amounts(person, year, month, gross, contributed):
    for plan in person.contribution_plans:
        if plan.source != "bank" or month not in plan.months or not plan.active(year, month):
            continue
        if plan.pct_of_pay is not None:
            yield gross * plan.pct_of_pay / 100
            continue
        key = (plan, year)
        to_date = contributed.get(key, plan.contributed_ytd(year))
        amount = max(0.0, plan.annual_target(year) - to_date) / max(1, plan._remaining_months(year, month))
        contributed[key] = to_date + amount
        yield amount


class LiquidityForecast:
    """Prefix cash requirements and the regular-flow balance at earmark checkpoints."""

    def __init__(self, person, schedule, when, lookahead, housing_and_debt, *, holds_ontario_tax):
        self.start = month_index(when.year, when.month)
        self.end = min(self.start + lookahead, month_index(person.model.end_year, 12))
        model = person.model
        tax = getattr(model, "income_tax_policy", None)
        tax = tax if getattr(tax, "owner", None) is person else None
        flows = defaultdict(list)
        anchors = []
        cash_items = getattr(getattr(model, "household", None), "items", {})
        changes = defaultdict(list)
        _schedule_flows(person, schedule, self.start, self.end, flows, anchors, changes, cash_items, tax)
        if tax is not None:
            for entry in tax.tax_settlements():
                due = entry.settlement
                index = month_index(due.year, due.month)
                balance = float(entry.balance - entry.amount_settled)
                if balance and self.start < index <= self.end:
                    anchors.append((index, due.day))
                    flows[index].append((due.day, 0.0 if holds_ontario_tax and balance > 0 else balance, True))
        elif person.taxes_owed or person.tax_refund_due:
            year = when.year + (when.month >= SETTLEMENT_MONTH)
            index = month_index(year, SETTLEMENT_MONTH)
            if self.start < index <= self.end:
                # Any payable is already in available_cash_after_tax's holdback.
                anchors.append((index, 31))
                flows[index].append((31, -person.tax_refund_due, True))

        net = regular = 0.0
        last_bill = max(anchors, default=(self.start, 0))
        spending = person.spending
        homes = [home for home in person.homes if not home.sold and home.ontario_rental is not None]
        jobs = person.jobs
        retires = person.get_period_at_age(person.retirement_age) if jobs else None
        pension_cash = sum(
            pension.get_annual_benefit() / 12 for pension in person.pensions if pension.commencement_factor is not None
        )
        costs_by_year = {
            year: sum(line.annual_amount / 12 for line in spending.categories.values() if line.active(year))
            + housing_and_debt
            - sum(float(home.ontario_rental.month_amounts(year)[0]) for home in homes)
            for year in range(when.year, _period(self.end)[0] + 1)
        }
        contributed = {}
        base_spending = spending.month_base()
        self.peaks = {}
        running_peak = 0.0
        for index in range(self.start + 1, self.end + 1):
            year, month = _period(index)
            gross, net_pay = _wages(jobs, retires, year, month) if jobs else (0.0, 0.0)
            for source in changes[index]:
                if source.amount_annual is not None:
                    base_spending = source.amount_annual / 12
                else:
                    base_spending *= 1 + source.change_pct / 100
            monthly_cost = base_spending + costs_by_year[year]
            contributions = sum(_plan_amounts(person, year, month, gross, contributed))
            if contributions > 0:
                last_bill = max(last_bill, (index, 32))
            monthly_flows = [
                (0, -net_pay - pension_cash, False),
                *flows[index],
                (32, monthly_cost + contributions, False),
            ]
            checkpoints = {}
            for day, amount, dated in sorted(monthly_flows, key=lambda flow: flow[0]):
                net += amount
                if not dated:
                    regular += amount
                running_peak = max(running_peak, net)
                checkpoints[day] = (running_peak, regular)
            self.peaks[index] = checkpoints
        self.peak, _ = self._balances_at(*last_bill)

    def _balances_at(self, index, day):
        checkpoints = self.peaks.get(index)
        if not checkpoints:
            return 0.0, 0.0
        return checkpoints[max(key for key in checkpoints if key <= day)]

    def reserve(self, earmarks) -> float:
        """Largest forecast gap or regular gap plus cash earmarked at the same checkpoint."""
        amount = self.peak
        for until in {day for day, _ in earmarks}:
            index = month_index(until.year, until.month)
            if self.start < index <= self.end:
                day = 32 if until.day == monthrange(until.year, until.month)[1] else until.day
                peak, regular = self._balances_at(index, day)
                due = sum(value for ends, value in earmarks if ends >= until)
                amount = max(amount, peak, due + regular)
        return amount


def _schedule_flows(person, schedule, start, end, flows, anchors, changes, items, tax):
    payrolls = {}
    start_year, _ = _period(start)
    end_year, _ = _period(end)
    for occurrence in schedule.life_events:
        year = occurrence.year
        if year < start_year or year > end_year:
            continue
        month = schedule.due_month(occurrence)
        index = month_index(year, month)
        if not start < index <= end:
            continue
        source = getattr(occurrence, "spec_source", None)
        pension = getattr(occurrence.event, "__self__", None)
        if isinstance(pension, CanadianPension) and pension.owner is person and tax is not None:
            on = occurrence.event_args[0]
            amount = pension.monthly_payment(on, rate_year=tax.rate_year(year)) - pension.monthly_withholding
            flows[index].append((on.day, -float(amount), False))
        if source is None:
            if occurrence.event == person.spending.add_expense and occurrence.event_args:
                bill_index = index + (occurrence.stage == "post_step")
                if bill_index <= end:
                    flows[bill_index].append((32, float(occurrence.event_args[0]), False))
                    anchors.append((bill_index, 32))
            continue
        if getattr(source, "person", None) != getattr(person, "spec_id", None):
            continue
        day = occurrence.day or 1
        action = getattr(source, "action", None)
        if action in ("one_time_expense", "recurring_expense"):
            # Spending events add a line to the combined end-of-month bills.
            amount = source.amount if action == "one_time_expense" else source.amount_annual
            flows[index].append((32, float(amount), False))
            anchors.append((index, 32))
        elif action == "change_spending":
            changes[index].append(source)
        elif action == "corporate_payroll" and tax is not None:
            corp = items[source.corporation]
            key = (corp, year)
            pay, payrolls[key] = monthly_pay(
                source.gross,
                source.withholding,
                payrolls.get(key, corp.payroll_ytd.get(year, YearToDate())),
                year=tax.payroll_rate_year(year),
                rates=tax.payroll_rates(year),
                ei_insurable=source.ei_insurable,
            )
            flows[index].append((day, -float(pay.net), False))
        elif action in ("rrsp_contribute", "contribute", "charitable_gift"):
            account = items.get(getattr(source, "account", None))
            amount = source.amount
            if amount is None and account is not None and account.room is not None:
                amount = account.room.forecast_contribution(source.deduction_year, year, source.room_fraction)
            if amount:
                flows[index].append((day, float(amount), True))
                anchors.append((index, day))
