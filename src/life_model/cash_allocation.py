# Copyright 2026 Spencer Williams
#
# Use of this source code is governed by an MIT license:
# https://github.com/sw23/life-model/blob/main/LICENSE

"""Standing allocation of spendable cash after bills."""

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_DOWN, Decimal
from typing import TYPE_CHECKING, ClassVar, Literal

from .account.bank import BankAccount
from .account.brokerage import BrokerageAccount
from .account.canadian import CanadianTFSA
from .account.fixed_income import FixedIncomeHolding
from .base_classes import FinancialAccount, Investment, TaxAdvantagedAccount
from .debt.liability import Liability
from .dependents.plan529 import Plan529
from .lifeevents import LifeEvents
from .liquidity import CashAllocationLiquidity, Earmark, LiquidityForecast
from .model import Event, EventKind, LifeModelAgent, snap_money
from .policies import available_cash_after_tax, cash_above_floor, move_from_bank, planned_rrsp_cash_reserve
from .tax.ontario_policy import OntarioRetirementPolicy

if TYPE_CHECKING:
    from .people.person import Person


@dataclass(kw_only=True)
class CashAllocationReserve:
    """An earmark active through its last date, optionally restricted to a window and months."""

    until: date
    amount: float = 0.0
    start: date | None = None
    months: list[int] | None = None
    rrsp_fraction: Decimal = Decimal(0)

    def active(self, when: date) -> bool:
        return (
            (self.start is None or self.start <= when)
            and when <= self.until
            and (self.months is None or when.month in self.months)
        )


@dataclass(kw_only=True)
class CashAllocationTarget:
    """Allocation to a named liability, home mortgage, TFSA or taxable investment."""

    id: str
    start: date | None = None
    end: date | None = None
    months: list[int] | None = None
    cash_fraction: Decimal = Decimal(1)
    amount_cap: float | None = None
    reserves: list[CashAllocationReserve] = field(default_factory=list)
    taxable_fraction: float = 0.5
    timing: Literal["month_end", "year_end", "year_start"] = "month_end"
    source_bank: str | None = None

    def active(self, when: date) -> bool:
        return (
            (self.start is None or self.start <= when)
            and (self.end is None or when <= self.end)
            and (self.months is None or when.month in self.months)
        )


@dataclass(kw_only=True)
class CashAllocationPolicy:
    """Route cash above reserves to targets, with after-tax ranking or a specified order."""

    order: Literal["after_tax_cost"] | list[str] = "after_tax_cost"
    targets: list[CashAllocationTarget] | None = None
    cash_floor: float = 0.0
    buffer_months: float = 0.0
    liquidity: CashAllocationLiquidity | None = None
    reserve_ontario_tax: bool = False
    reserve_unpaid_tax: bool = True
    reserve_rrsp_fraction: Decimal = Decimal(0)
    reserves: list[CashAllocationReserve] = field(default_factory=list)

    def __post_init__(self) -> None:
        ids = [target.id for target in self.targets or ()]
        if len(set(ids)) != len(ids):
            raise ValueError("Cash allocation target ids must be unique")
        if isinstance(self.order, list) and (self.targets is None or sorted(self.order) != sorted(ids)):
            raise ValueError("An explicit cash allocation order must list each configured target id once")


def _dated_reserves(person: "Person", when: date, reserves: list[CashAllocationReserve]) -> float:
    return (
        sum(
            r.amount + planned_rrsp_cash_reserve(person, when.year, r.rrsp_fraction) for r in reserves if r.active(when)
        )
        if reserves
        else 0.0
    )


def _forecast_earmarks(person, when, reserves):
    for reserve in reserves:
        if not reserve.active(when):
            continue
        if reserve.amount:
            yield Earmark(reserve.until, reserve.amount)
        if reserve.rrsp_fraction:
            amount = planned_rrsp_cash_reserve(person, when.year, reserve.rrsp_fraction)
            yield Earmark(reserve.until, amount, when.year)


def _liability_id(debt: Liability) -> str:
    return debt.allocation_id or f"liability-{debt.unique_id}"


def _resolve(person: "Person", policy: CashAllocationPolicy):
    if policy.targets is None:
        return [(CashAllocationTarget(id=_liability_id(debt)), debt) for debt in person.liabilities]

    from .people.person import Person

    model = person.model
    named = {
        _liability_id(debt): debt
        for owner in model.agents_by_type.get(Person, ())
        if not owner.is_deceased
        for debt in owner.liabilities
    }
    named.update(
        {
            a.spec_id: a
            for a in (
                *person.tfsas,
                *person.brokerage_accounts,
                *person.bank_accounts,
                *person.fixed_income_holdings,
                *person.traditional_iras,
                *person.roth_iras,
                *person.hsas,
                *person.plan_529s,
            )
            if getattr(a, "spec_id", None) is not None
        }
    )
    return [(target, named.get(target.id)) for target in policy.targets]


def _score(target: CashAllocationTarget, item, marginal_rate: float) -> float:
    if isinstance(item, Liability):
        return item.effective_rate_pct * (1 - item.deductible_share * marginal_rate)
    if isinstance(item, BankAccount):
        return item.expected_annual_yield_pct * (1 - marginal_rate)
    if isinstance(item, BrokerageAccount):
        return item.expected_growth_rate * (1 - target.taxable_fraction * marginal_rate)
    if isinstance(item, Investment):
        return item.expected_growth_rate
    if isinstance(item, FixedIncomeHolding):
        return item.expected_return_pct * (1 if item.tax_exempt else 1 - marginal_rate)
    return 0.0


def _cash_rate(person: "Person", cash: float, marginal_rate: float) -> float:
    if cash <= 0:
        return 0.0
    weighted_rate = sum(
        (a.balance / cash) * a.expected_annual_yield_pct for a in person.usable_bank_accounts if not a.reserve
    )
    return weighted_rate * (1 - marginal_rate)


def _available_cash(cash: float, holdback: float, reserved: float, *, timing: str) -> float:
    if timing != "month_end":
        return max(0.0, cash - reserved - holdback)
    return cash_above_floor(max(0.0, cash - holdback), reserved)


@dataclass
class _Candidate:
    target: CashAllocationTarget
    item: Liability | FinancialAccount | None
    source: BankAccount | None = None
    reserves: float = 0.0
    reason: str | None = None

    def balance(self, person: "Person") -> float:
        if self.target.source_bank is None:
            return person.usable_bank_balance
        return self.source.balance if self.source is not None and self.source is not self.item else 0.0


def _eligible(item, timing: str) -> bool:
    if timing == "year_start":
        return isinstance(item, (TaxAdvantagedAccount, Plan529))
    if timing == "year_end":
        return isinstance(item, (BrokerageAccount, BankAccount, FixedIncomeHolding))
    return isinstance(item, (Liability, CanadianTFSA, BrokerageAccount))


def _prepare(person: "Person", policy: CashAllocationPolicy, when: date, reserved: float, *, timing: str):
    sources = {b.spec_id: b for b in person.bank_accounts if not b.reserve and getattr(b, "spec_id", None)}
    candidates = []
    for target, item in _resolve(person, policy):
        if target.timing != timing:
            continue
        candidate = _Candidate(target, item, sources.get(target.source_bank))
        if not target.active(when):
            candidate.reason = "out_of_window"
        elif not _eligible(item, timing):
            candidate.reason = "unavailable"
        elif (target.amount_cap is not None and target.amount_cap < 0.01) or (
            isinstance(item, Liability) and item.prepay_capacity(when) <= 0
        ):
            candidate.reason = "at_capacity"
        elif isinstance(item, CanadianTFSA) and item.remaining_contribution_room() < 0.01:
            candidate.reason = "no_room"
        else:
            candidate.reserves = _dated_reserves(person, when, target.reserves)
            available = _available_cash(candidate.balance(person), 0.0, reserved + candidate.reserves, timing=timing)
            if available < (0.01 if timing == "month_end" else 1) or not target.cash_fraction:
                candidate.reason = "no_surplus"
        candidates.append(candidate)
    return candidates


def _fund(person, candidate: _Candidate, when, available, rate, cash_rate) -> tuple[float, str | None]:
    if candidate.reason is not None:
        return 0.0, candidate.reason
    if rate is not None and cash_rate is not None and rate < cash_rate:
        return 0.0, "below_cash"
    target, item = candidate.target, candidate.item
    capacity = target.amount_cap if target.amount_cap is not None else float("inf")
    if isinstance(item, CanadianTFSA):
        room = item.remaining_contribution_room()
        if room < 0.01:
            return 0.0, "no_room"
        capacity = min(capacity, room)
    if target.timing != "month_end" and available < 1:
        return 0.0, "no_surplus"
    requested = min(Decimal(str(available)) * Decimal(str(target.cash_fraction)), Decimal(str(capacity)))
    if target.timing == "month_end":
        requested = requested.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    if requested < Decimal("0.01"):
        return 0.0, "no_surplus"
    if isinstance(item, Liability):
        amount = item.prepay(requested, when, payer=person)
    else:
        amount = move_from_bank(person, item, float(requested), cause="cash allocation", source_bank=candidate.source)
    return amount, None if amount else "no_surplus"


class CashAllocationRunner(LifeModelAgent):
    """Allocate at LifeEvents priority 10, after earlier dates and before last-day events.

    Year-end targets run at priority 15, after tax settlement and escalators.
    Year-start targets run at priority 10, after contribution limits are refreshed.
    """

    STEP_PRIORITY: ClassVar[dict[str, int]] = {"on_year_start": 10, "on_year_end": 15}

    def __init__(self, model, schedule: LifeEvents):
        super().__init__(model)
        self.people: list[Person] = []
        self.schedule = schedule
        self.monthly_bills: dict[Person, tuple[float, float, dict | None]] = {}
        self.forecast_cache_year = None
        self.forecast_cache = {}
        self.pending: list[tuple[Person, CashAllocationPolicy, date, Event]] = []
        self.marginal_rates: dict[Person, tuple[int, float]] = {}
        schedule.month_end_callbacks.append(self.allocate)

    @classmethod
    def for_model(cls, model, schedule: LifeEvents | None = None) -> "CashAllocationRunner":
        runner = getattr(model, "_cash_allocation_runner", None)
        if runner is None:
            if schedule is None:
                schedule = getattr(getattr(model, "household", None), "life_events", None)
            runner = cls(model, schedule if schedule is not None else LifeEvents(model))
            model._cash_allocation_runner = runner
        return runner

    def watch(self, person: "Person") -> None:
        if person not in self.people:
            self.people.append(person)

    def allocate(self, when: date) -> None:
        for person in self.people:
            policy = person.cash_allocation
            if policy is None or person.is_deceased:
                continue
            year_end = when.month == 12 and any(t.timing == "year_end" for t in policy.targets or ())
            bills, _, _ = self.monthly_bills.get(person, (0.0, 0.0, None))
            event = self._allocation_event(person, policy, when, bills)
            self.allocate_targets(person, policy, when, event, timing="month_end")
            if year_end:
                self.pending.append((person, policy, when, event))
            self.model.event_log.add(event)

    @staticmethod
    def _allocation_event(person, policy, when, bills):
        buffer = policy.buffer_months * bills
        rrsp = planned_rrsp_cash_reserve(person, when.year, policy.reserve_rrsp_fraction)
        dated = _dated_reserves(person, when, policy.reserves)
        return Event(
            EventKind.CASH_ALLOCATION,
            person=person,
            amount=0.0,
            message=f"{person.name} allocated surplus cash",
            date=when.isoformat(),
            tax_holdback=0.0,
            tax_holdback_phase=None,
            cash_floor=policy.cash_floor,
            buffer=buffer,
            rrsp_reserve=rrsp,
            dated_reserves=dated,
            reserved_cash=policy.cash_floor + buffer + rrsp + dated,
            targets=[],
        )

    def on_year_start(self) -> None:
        when = date(self.model.year, 1, 1)
        for person in self.people:
            policy = person.cash_allocation
            if policy is None or person.is_deceased or not any(t.timing == "year_start" for t in policy.targets or ()):
                continue
            event = self._allocation_event(person, policy, when, 0.0)
            self.allocate_targets(person, policy, when, event, timing="year_start")
            self.model.event_log.add(event)

    def tax_estimates(self, person, policy, when, cash, event, timing, *, fundable: bool, draft=None) -> float:
        tax = getattr(person.model, "income_tax_policy", None)
        ontario = isinstance(tax, OntarioRetirementPolicy) and tax.owner is person
        if policy.reserve_ontario_tax and not ontario:
            raise ValueError("Reserving Ontario tax requires the owner's Ontario return policy")
        cache_year, marginal = self.marginal_rates.get(person, (0, 0.0))
        if cache_year != when.year:
            marginal = 0.0
        if not fundable:
            return marginal

        needs_marginal = ontario and policy.order == "after_tax_cost" and cache_year != when.year
        if draft is None and needs_marginal and policy.reserve_ontario_tax and tax.needs_allocation_draft():
            draft = tax.allocation_draft_return()
        if needs_marginal:
            marginal = tax.projected_marginal_rate() if draft is None else tax.projected_marginal_rate(draft=draft)
            self.marginal_rates[person] = (when.year, marginal)
        holdback = 0.0
        if policy.reserve_ontario_tax:
            reserve = tax.cash_reserve_for_tax() if draft is None else tax.cash_reserve_for_tax(draft=draft)
            holdback = float(reserve)
        elif not ontario and policy.reserve_unpaid_tax:
            holdback = cash - available_cash_after_tax(person)
        details = event.details
        if details["tax_holdback_phase"] is None:
            details.update(tax_holdback=holdback, tax_holdback_phase=timing)
        if timing != "month_end":
            details[f"{timing}_tax_holdback"] = holdback
        return marginal

    def allocate_targets(self, person, policy, when, event, *, timing) -> None:
        cash = person.usable_bank_balance
        details = event.details
        base_reserved = details["reserved_cash"] - details.get("liquidity_reserve", 0.0)
        candidates = _prepare(person, policy, when, base_reserved, timing=timing)
        fundable = any(c.reason is None for c in candidates)
        reserved = base_reserved
        target_reserves = None
        draft = payable_anchor = forecast = None
        if policy.liquidity is not None and fundable:
            _, housing, debts = self.monthly_bills.get(person, (0.0, 0.0, None))
            if self.forecast_cache_year != when.year:
                self.forecast_cache_year = when.year
                self.forecast_cache.clear()

            def make_forecast():
                return LiquidityForecast(
                    person,
                    self.schedule,
                    when,
                    policy.liquidity.lookahead_months,
                    housing,
                    debts,
                    holds_ontario_tax=policy.reserve_ontario_tax,
                    cache=self.forecast_cache,
                )

            forecast = make_forecast()
            earmarks = list(_forecast_earmarks(person, when, policy.reserves))
            if details["rrsp_reserve"]:
                earmarks.append(Earmark(date(when.year, 12, 31), details["rrsp_reserve"], when.year))
            floor = policy.cash_floor + details["buffer"]
            target_earmarks = {
                c.target.id: list(_forecast_earmarks(person, when, c.target.reserves))
                for c in candidates
                if c.reason is None and c.reserves
            }

            def reserve_for_targets(due=None):
                global_reserve = max(base_reserved, floor + forecast.reserve(earmarks, draft_payable_on=due))
                return global_reserve, {
                    c.target.id: max(
                        global_reserve,
                        base_reserved + c.reserves,
                        floor + forecast.reserve(earmarks + target_earmarks[c.target.id], draft_payable_on=due)
                        if c.target.id in target_earmarks
                        else 0.0,
                    )
                    for c in candidates
                }

            def has_surplus(candidate, amounts):
                available = _available_cash(candidate.balance(person), 0.0, amounts[candidate.target.id], timing=timing)
                return candidate.reason is None and available >= (0.01 if timing == "month_end" else 1)

            reserved, target_reserves = reserve_for_targets()
            fundable = any(has_surplus(c, target_reserves) for c in candidates)
            tax = getattr(person.model, "income_tax_policy", None)
            if (
                fundable
                and policy.reserve_ontario_tax
                and isinstance(tax, OntarioRetirementPolicy)
                and tax.owner is person
            ):
                due = tax.settlement_dates[when.year]
                if when.year not in tax.returns and forecast.in_window(due):
                    draft = tax.allocation_draft_return()
                    if draft.balance > 0:
                        payable_anchor = due
                        reserved, target_reserves = reserve_for_targets(payable_anchor)
                        fundable = any(has_surplus(c, target_reserves) for c in candidates)
        if policy.liquidity is not None:
            key = "liquidity_reserve" if timing == "month_end" else f"{timing}_liquidity_reserve"
            details[key] = reserved - base_reserved
            if timing == "month_end":
                details["reserved_cash"] = reserved
        marginal = self.tax_estimates(person, policy, when, cash, event, timing, fundable=fundable, draft=draft)
        holdback = details["tax_holdback"] if timing == "month_end" else details.get(f"{timing}_tax_holdback", 0.0)
        surplus = _available_cash(cash, holdback, reserved, timing=timing)
        ranked = policy.order == "after_tax_cost"
        cash_rate = _cash_rate(person, cash, marginal) if ranked else None
        scores = {c.target.id: _score(c.target, c.item, marginal) for c in candidates} if ranked else {}
        if ranked:
            candidates.sort(key=lambda c: (-scores[c.target.id], c.target.id))
        else:
            positions = {key: index for index, key in enumerate(policy.order)}
            candidates.sort(key=lambda c: positions[c.target.id])

        if timing == "month_end":
            event.details.update(cash_before=cash, surplus=surplus, cash_rate_pct=cash_rate, marginal_rate=marginal)
        else:
            details.update(
                {
                    f"{timing}_cash_before": cash,
                    f"{timing}_surplus": surplus,
                    f"{timing}_tax_holdback": holdback,
                }
            )
            if details["tax_holdback_phase"] == timing:
                details.update(marginal_rate=marginal, cash_rate_pct=cash_rate)

        phase_paid = 0.0
        for index, candidate in enumerate(candidates):
            target_id = candidate.target.id
            target_reserved = (
                base_reserved + candidate.reserves if target_reserves is None else target_reserves[target_id]
            )
            available = _available_cash(candidate.balance(person), holdback, target_reserved, timing=timing)
            score = scores.get(target_id)
            replacement_limited = False
            if (forecast is not None and policy.liquidity.price_replacement_cash
                and isinstance(candidate.item, Liability) and candidate.reason is None
                and available >= 0.01 and (score is None or score >= cash_rate)):
                rate = score if score is not None else _score(candidate.target, candidate.item, marginal)
                economic_reserve = floor + forecast.reserve(
                    earmarks + target_earmarks.get(target_id, []),
                    draft_payable_on=payable_anchor,
                    through_window=True,
                ) - forecast.affordable_replacement_cash(rate, marginal, self.schedule)
                limited = _available_cash(candidate.balance(person), holdback,
                                          max(target_reserved, economic_reserve), timing=timing)
                replacement_limited = limited < available
                available = limited
            amount, reason = _fund(person, candidate, when, available, score, cash_rate)
            if replacement_limited and reason == "no_surplus":
                reason = "replacement_cost"
            event.details["targets"].append(
                {
                    "id": target_id,
                    "amount": amount,
                    "reason": reason,
                    "rate_pct": scores.get(target_id),
                    "reserves": candidate.reserves,
                }
            )
            event.amount = snap_money(event.amount + amount)
            phase_paid = snap_money(phase_paid + amount)
            if (
                forecast is not None
                and amount > 0
                and isinstance(candidate.item, Liability)
                and candidate.item.balance <= 0
                and index + 1 < len(candidates)
            ):
                forecast = make_forecast()
                reserved, target_reserves = reserve_for_targets(payable_anchor)
                details[key] = reserved - base_reserved
                surplus_key = "surplus" if timing == "month_end" else f"{timing}_surplus"
                details[surplus_key] = phase_paid + _available_cash(
                    person.usable_bank_balance, holdback, reserved, timing=timing
                )
                if timing == "month_end":
                    details["reserved_cash"] = reserved

    def on_year_end(self) -> None:
        for person, policy, when, event in self.pending:
            self.allocate_targets(person, policy, when, event, timing="year_end")
        self.pending.clear()
