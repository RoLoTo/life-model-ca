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
from .debt.liability import Liability
from .lifeevents import LifeEvents
from .model import Event, EventKind, LifeModelAgent, snap_money
from .policies import cash_above_floor, move_from_bank, planned_rrsp_cash_reserve
from .tax.ontario_policy import OntarioRetirementPolicy, cash_reserve_for_owner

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
    timing: Literal["month_end", "year_end"] = "month_end"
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
    reserve_ontario_tax: bool = False
    reserve_rrsp_fraction: Decimal = Decimal(0)
    reserves: list[CashAllocationReserve] = field(default_factory=list)


def _dated_reserves(person: "Person", when: date, reserves: list[CashAllocationReserve]) -> float:
    return sum(
        r.amount + planned_rrsp_cash_reserve(person, when.year, r.rrsp_fraction) for r in reserves if r.active(when)
    )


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
            for a in (*person.tfsas, *person.brokerage_accounts, *person.bank_accounts)
            if getattr(a, "spec_id", None) is not None
        }
    )
    return [(target, named.get(target.id)) for target in policy.targets]


def _score(target: CashAllocationTarget, item, marginal_rate: float) -> float:
    if isinstance(item, Liability):
        return item.effective_rate_pct * (1 - item.deductible_share * marginal_rate)
    if isinstance(item, BankAccount):
        return item.interest_rate * (1 - marginal_rate)
    if isinstance(item, CanadianTFSA):
        return item.growth_rate
    if isinstance(item, BrokerageAccount):
        return item.growth_rate * (1 - target.taxable_fraction * marginal_rate)
    return 0.0


def _cash_rate(person: "Person", cash: float, marginal_rate: float) -> float:
    if cash <= 0:
        return 0.0
    weighted_rate = sum((a.balance / cash) * a.interest_rate for a in person.usable_bank_accounts if not a.reserve)
    return weighted_rate * (1 - marginal_rate)


def _available_cash(cash: float, holdback: float, reserved: float, *, timing: str) -> float:
    if timing == "year_end":
        return max(0.0, cash - reserved - holdback)
    return cash_above_floor(max(0.0, cash - holdback), reserved)


def _allocate_targets(person: "Person", policy: CashAllocationPolicy, when: date, event: Event, *, timing: str):
    cash = person.usable_bank_balance
    holdback = event.details["tax_holdback"]
    reserved = event.details["reserved_cash"]
    surplus = _available_cash(cash, holdback, reserved, timing=timing)
    marginal_rate = 0.0
    tax = getattr(person.model, "income_tax_policy", None)
    ranked = policy.order == "after_tax_cost"
    pairs = [(target, item) for target, item in _resolve(person, policy) if target.timing == timing]
    if ranked and pairs and isinstance(tax, OntarioRetirementPolicy) and tax.owner is person:
        marginal_rate = tax.projected_marginal_rate()
    cash_rate = _cash_rate(person, cash, marginal_rate) if ranked else None
    scores = {target.id: _score(target, item, marginal_rate) for target, item in pairs} if ranked else {}
    if ranked:
        pairs.sort(key=lambda pair: (-scores[pair[0].id], pair[0].id))
    else:
        positions = {key: index for index, key in enumerate(policy.order)}
        pairs.sort(key=lambda pair: positions[pair[0].id])

    if timing == "month_end":
        event.details.update(cash_before=cash, surplus=surplus, cash_rate_pct=cash_rate, marginal_rate=marginal_rate)
    else:
        event.details.update(year_end_cash_before=cash, year_end_surplus=surplus)

    sources = {b.spec_id: b for b in person.bank_accounts if not b.reserve and getattr(b, "spec_id", None)}
    for target, item in pairs:
        extra_reserve = _dated_reserves(person, when, target.reserves) if target.active(when) else 0.0
        source = sources.get(target.source_bank)
        if target.source_bank is None:
            balance = person.usable_bank_balance
        else:
            balance = source.balance if source is not None and source is not item else 0.0
        available = _available_cash(balance, holdback, reserved + extra_reserve, timing=timing)
        amount, reason = _fund(person, target, item, when, available, scores.get(target.id), cash_rate, source)
        event.details["targets"].append(
            {
                "id": target.id,
                "amount": amount,
                "reason": reason,
                "rate_pct": scores.get(target.id),
                "reserves": extra_reserve,
            }
        )
        event.amount = snap_money(event.amount + amount)


def _fund(person, target, item, when, available, rate, cash_rate, source) -> tuple[float, str | None]:
    if not target.active(when):
        return 0.0, "out_of_window"
    if item is None:
        return 0.0, "unavailable"
    if rate is not None and cash_rate is not None and rate < cash_rate:
        return 0.0, "below_cash"
    capacity = target.amount_cap if target.amount_cap is not None else float("inf")
    if isinstance(item, Liability) and item.prepay_capacity(when) <= 0:
        return 0.0, "at_capacity"
    if isinstance(item, CanadianTFSA):
        room = item.remaining_contribution_room()
        if room < 0.01:
            return 0.0, "no_room"
        capacity = min(capacity, room)
    if capacity < 0.01:
        return 0.0, "at_capacity"
    if target.timing == "year_end" and available < 1:
        return 0.0, "no_surplus"
    requested = min(Decimal(str(available)) * Decimal(str(target.cash_fraction)), Decimal(str(capacity)))
    if target.timing == "month_end":
        requested = requested.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    if requested < Decimal("0.01"):
        return 0.0, "no_surplus"
    if isinstance(item, Liability):
        amount = item.prepay(requested, when, payer=person)
    else:
        amount = move_from_bank(person, item, float(requested), cause="cash allocation", source_bank=source)
    return amount, None if amount else "no_surplus"


class CashAllocationRunner(LifeModelAgent):
    """Allocate at the end of the priority-10 LifeEvents stage, before same-day events.

    December's optional year-end targets run at priority 15, after tax settlement and
    escalators, at the same point as a taxable savings sweep.
    """

    STEP_PRIORITY: ClassVar[dict[str, int]] = {"on_year_end": 15}

    def __init__(self, model, schedule: LifeEvents):
        super().__init__(model)
        self.people: list[Person] = []
        self.pending: list[tuple[Person, CashAllocationPolicy, date, Event, bool]] = []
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
            monthly_active = policy.targets is None or any(
                t.timing == "month_end" and t.active(when) for t in policy.targets
            )
            defer_holdback = (
                year_end
                and not monthly_active
                and any(t.timing == "year_end" and t.active(when) for t in policy.targets or ())
            )
            holdback = None if defer_holdback else self.holdback(person, policy)
            spending = person.spending
            buffer = policy.buffer_months * (spending.month_base() + sum(spending.category_month_lines().values()))
            rrsp = planned_rrsp_cash_reserve(person, when.year, policy.reserve_rrsp_fraction)
            dated = _dated_reserves(person, when, policy.reserves)
            event = Event(
                EventKind.CASH_ALLOCATION,
                person=person,
                amount=0.0,
                message=f"{person.name} allocated surplus cash",
                date=when.isoformat(),
                tax_holdback=holdback or 0.0,
                tax_holdback_phase="year_end" if defer_holdback else "month_end",
                cash_floor=policy.cash_floor,
                buffer=buffer,
                rrsp_reserve=rrsp,
                dated_reserves=dated,
                reserved_cash=policy.cash_floor + buffer + rrsp + dated,
                targets=[],
            )
            _allocate_targets(person, policy, when, event, timing="month_end")
            if year_end:
                self.pending.append((person, policy, when, event, defer_holdback))
            self.model.event_log.add(event)

    @staticmethod
    def holdback(person: "Person", policy: CashAllocationPolicy) -> float:
        return float(cash_reserve_for_owner(person)) if policy.reserve_ontario_tax else 0.0

    def on_year_end(self) -> None:
        for person, policy, when, event, defer_holdback in self.pending:
            if defer_holdback:
                event.details["tax_holdback"] = self.holdback(person, policy)
            _allocate_targets(person, policy, when, event, timing="year_end")
        self.pending.clear()
