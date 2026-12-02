"""Canadian registered-account rules for a resident owner.

The account classes reuse Life Model's investment balances and payment sources. Tax
settlement is a separate jurisdiction rule. The TFSA dollar limits are explicit inputs.
"""

from collections.abc import Mapping
from datetime import date
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import ClassVar

from ..base_classes import FinancialAccount, TaxAdvantagedAccount, TaxTreatment
from ..canada.payroll import cents
from ..cash_funding import FundingQuote, WithdrawalBucket
from ..ledger import FlowKind
from ..model import Event, EventKind, LifeModelAgent, snap_money
from ..tax.income import IncomeType
from ..tax.registered_withholding import cash_draw_for_target, lump_sum_withholding

D = Decimal
# CRA prescribed factors for ordinary post-1992 RRIFs.
_RRIF_FACTORS = tuple(
    map(
        D,
        (
            ".0528",
            ".0540",
            ".0553",
            ".0567",
            ".0582",
            ".0598",
            ".0617",
            ".0636",
            ".0658",
            ".0682",
            ".0708",
            ".0738",
            ".0771",
            ".0808",
            ".0851",
            ".0899",
            ".0955",
            ".1021",
            ".1099",
            ".1192",
            ".1306",
            ".1449",
            ".1634",
            ".1879",
        ),
    )
)


def rrif_factor(age_at_year_start: int) -> Decimal:
    if age_at_year_start < 0:
        raise ValueError("The RRIF age cannot be negative")
    if age_at_year_start < 71:
        return D(1) / (90 - age_at_year_start)
    if age_at_year_start >= 95:
        return D(".20")
    return _RRIF_FACTORS[age_at_year_start - 71]


def age_on(birth: date, day: date) -> int:
    return day.year - birth.year - ((day.month, day.day) < (birth.month, birth.day))


class RegisteredBalanceShortfall(ValueError):
    def __init__(self, account, on: date, amount: Decimal):
        self.account = getattr(account, "spec_id", None)
        self.person = getattr(account.owner, "spec_id", None)
        self.on = on
        self.amount = amount
        super().__init__(f"Registered account {self.account} is short CAD {amount:.2f} on {on.isoformat()}")


def _check_registered_cash(account, on: date, amount: Decimal) -> None:
    if not amount.is_finite() or amount < 0 or amount != cents(amount):
        raise ValueError("A registered movement needs a nonnegative whole-cent amount")
    if (on.year, on.month) != (account.model.year, account.model.month):
        raise ValueError("A registered movement must occur in its scheduled month")
    balance = _whole_cent_balance(account)
    if amount > balance:
        raise RegisteredBalanceShortfall(account, on, amount - balance)


def withdraw_registered(
    account,
    bank,
    on: date,
    *,
    amount: Decimal,
    withholding: Decimal | None,
    year_to_date_target: bool,
    cap_to_balance: bool = False,
    taxable_income_target: Decimal | None = None,
) -> None:
    """Fund a dated cash withdrawal from one registered account."""

    owner = account.owner
    if bank.owner is not owner or bank not in owner.usable_bank_accounts or bank.reserve:
        raise ValueError("A registered withdrawal needs the owner's available bank account")
    deferred = isinstance(account, CanadianRetirementAccount)
    if not deferred and (withholding or year_to_date_target or taxable_income_target is not None):
        raise ValueError("TFSA withdrawals have no withholding or taxable annual target")
    if amount <= 0:
        raise ValueError("A registered withdrawal needs a positive amount")
    if year_to_date_target:
        amount = max(D(0), amount - account.withdrawals_this_year)
    if cap_to_balance:
        amount = min(amount, _whole_cent_balance(account))
        source = "pretax" if deferred else "tax_free"
        floor = owner.withdrawal_floors.get(source, 0.0)
        if floor:
            accounts = owner.canadian_deferred if deferred else owner.tfsas
            spare = D(str(snap_money(sum(a.balance for a in accounts) - floor))).quantize(D(".01"), rounding=ROUND_DOWN)
            amount = min(amount, max(D(0), spare))
    policy = account.model.tax_policy_for(account.owner)
    if deferred and getattr(policy, "owner", None) is not owner:
        raise ValueError("A withdrawal from a Canadian deferred account needs the Ontario return policy")
    if taxable_income_target is not None:
        gross_needed = policy.gross_for_taxable_income_target(
            D(str(taxable_income_target)),
            is_noneligible_dividend=False,
            max_gross=amount,
            registered_account=account,
        )
        amount = min(amount, gross_needed)
    _check_registered_cash(account, on, amount)
    if withholding is None:
        withholding = (
            lump_sum_withholding(amount, account.remaining_minimum(on.year))
            if deferred and policy.estimate_registered_withholding
            else D(0)
        )
    if not 0 <= withholding <= amount or withholding != cents(withholding):
        raise ValueError("Withholding cannot exceed the additional withdrawal")
    if amount:
        _credit_registered_cash(account, bank, on, amount, withholding)
        if deferred:
            owner.stat_pretax_withdrawals = snap_money(owner.stat_pretax_withdrawals + float(amount))


def _whole_cent_balance(account) -> Decimal:
    return max(D(0), D(str(snap_money(account.balance))).quantize(D(".01"), rounding=ROUND_DOWN))


def _credit_registered_cash(account, bank, on: date, amount: Decimal, withholding: Decimal) -> None:
    from ..tax.payments import payments_for

    owner = account.owner
    account.balance = snap_money(account.balance)
    if isinstance(account, CanadianRetirementAccount):
        kind = account.kind
        account.distribute(float(amount), source="cash withdrawal")
        if withholding:
            payments_for(owner, on.year).add_withholding(kind, federal=float(withholding))
    else:
        kind = "TFSA"
        account.withdraw(float(amount))
    cause = f"{kind} cash withdrawal on {on.isoformat()}"
    net = amount - withholding
    if bank is None:
        owner.receive_cash(float(net), kind=FlowKind.WITHDRAWAL, from_account=account, cause=cause)
    else:
        bank.deposit(float(net))
        account.model.ledger.post(float(net), FlowKind.WITHDRAWAL, from_account=account, to_account=bank, cause=cause)
    account.model.ledger.post(float(withholding), FlowKind.TAX, from_account=account, sink="CRA", cause=cause)
    account.model.event_log.add(
        Event(
            EventKind.REGISTERED_WITHDRAWAL,
            person=owner,
            account=account,
            cause=cause,
            date=on.isoformat(),
            account_kind=kind,
            gross_cad=str(amount),
            withheld_cad=str(withholding),
            net_cad=str(net),
        )
    )


def draw_registered_cash_after_withholding(owner, amount: float, *, max_gross: Decimal | None = None) -> float:
    """Raise cash for household bills with the statutory withholding estimated per draw.

    Gross withdrawals across the owner's Canadian deferred accounts are capped at ``max_gross`` and
    at the balance above any protected ``pretax`` withdrawal floor.
    """
    on = date(owner.model.year, owner.model.month, 1)
    target = D(str(snap_money(amount))).quantize(D(".01"), rounding=ROUND_UP)
    if target <= 0:
        return 0.0
    remaining_gross: Decimal | None = None
    floor = owner.withdrawal_floors.get("pretax", 0.0)
    if floor:
        total_pretax = D(str(snap_money(owner.pretax_account_balance)))
        spare = (total_pretax - D(str(snap_money(floor)))).quantize(D(".01"), rounding=ROUND_DOWN)
        remaining_gross = max(D(0), spare)
    if max_gross is not None:
        cap = max(D(0), max_gross.quantize(D(".01"), rounding=ROUND_DOWN))
        remaining_gross = cap if remaining_gross is None else min(remaining_gross, cap)
    received = D(0)
    for account in owner.accounts_for_draw("canadian_deferred"):
        if received >= target or (remaining_gross is not None and remaining_gross <= 0):
            break
        net, gross = account.draw_cash_with_withholding(target - received, on, remaining_gross)
        received += net
        if remaining_gross is not None:
            remaining_gross -= gross
    return float(received)


def transfer_rrsp_to_rrif(rrsp, rrif, on: date, amount: Decimal | None, *, cap_to_balance: bool = False) -> None:
    """Move principal between the owner's registered accounts without a cash withdrawal."""
    if rrsp.kind != "RRSP" or rrif.kind != "RRIF" or rrsp.owner is not rrif.owner:
        raise ValueError("A direct transfer needs an existing RRSP and RRIF of the same owner")
    available = _whole_cent_balance(rrsp)
    if amount is None:
        amount = available
    elif cap_to_balance:
        amount = min(amount, available)
    _check_registered_cash(rrsp, on, amount)
    if not amount:
        return
    if rrsp.spousal_contributor is not None:
        if rrif.spousal_contributor not in (None, rrsp.spousal_contributor):
            raise ValueError("A spousal transfer requires a compatible contributor")
        rrif.spousal_contributor = rrsp.spousal_contributor
    FinancialAccount.withdraw(rrsp, float(amount))
    rrif.deposit(float(amount))
    cause = f"Direct RRSP-to-RRIF transfer on {on.isoformat()}"
    rrsp.model.ledger.post(float(amount), FlowKind.TRANSFER, from_account=rrsp, to_account=rrif, cause=cause)
    rrsp.model.event_log.add(
        Event(
            EventKind.RRSP_TO_RRIF,
            person=rrsp.owner,
            account=rrif,
            amount=float(amount),
            cause=cause,
            date=on.isoformat(),
        )
    )


class RRSPContributionRoom(LifeModelAgent):
    """Available cash-contribution room shared by all of one person's RRSPs."""

    def __init__(
        self,
        owner,
        *,
        available: Decimal,
        annual_additions: Mapping[int, Decimal] = (),
        deduction_limits: Mapping[int, Decimal] = (),
        annual_dollar_limits: Mapping[int, Decimal] = (),
        pension_adjustments: Mapping[int, Decimal] = (),
    ):
        additions = dict(annual_additions)
        limits = dict(deduction_limits)
        dollar_limits = dict(annual_dollar_limits)
        adjustments = dict(pension_adjustments)
        amounts = (available, *additions.values(), *limits.values(), *dollar_limits.values(), *adjustments.values())
        if any(not amount.is_finite() or amount < 0 or amount != cents(amount) for amount in amounts):
            raise ValueError(
                "RRSP room, additions, limits and pension adjustments must be nonnegative whole-cent amounts"
            )
        super().__init__(owner.model)
        self.owner = owner
        self.available = available
        owner.rrsp_room = self
        self.annual_additions = additions
        self.deduction_limits = limits
        self.annual_dollar_limits = dollar_limits
        self.pension_adjustments = adjustments
        self.computed_additions: dict[int, Decimal] = {}
        self.opening_by_year: dict[int, Decimal] = {}

    def earned_income_addition(self, year: int) -> Decimal:
        """New RRSP room added on January 1 of ``year`` from explicit additions or prior-year earned income."""
        if year in self.annual_additions:
            return self.annual_additions[year]
        if year in self.computed_additions:
            return self.computed_additions[year]
        if year not in self.annual_dollar_limits:
            return D(0)
        policy = self.model.tax_policy_for(self.owner)
        prior_year = year - 1
        if policy is None or prior_year not in policy.returns:
            raise ValueError(f"RRSP room for {year} requires settled {prior_year} Ontario earned income")
        facts = policy.returns[prior_year].working_income
        # ITA s. 146(1) earned income: employment, taxable option benefits and net rental profit or loss.
        earned = facts.get("salary", D(0)) + facts.get("option_benefit", D(0)) + facts.get("rental_net_income", D(0))
        raw = max(D(0), cents(earned * D(".18")))
        pa = self.pension_adjustments.get(prior_year, D(0))
        return max(D(0), min(self.annual_dollar_limits[year], raw) - pa)

    def deduction_limit_for(self, year: int, policy=None) -> Decimal | None:
        """Total RRSP deduction limit available for ``year``, combining carryforward and annual additions."""
        if year in self.deduction_limits:
            return self.deduction_limits[year]
        if not self.annual_dollar_limits:
            return None
        start = self.model.start_year
        if year < start:
            return None
        base = self.deduction_limits.get(start, self.opening_by_year.get(start, self.available))
        if year == start:
            return base
        if policy is None:
            policy = self.model.tax_policy_for(self.owner)
        deductions = policy.rrsp_deductions if policy is not None else {}
        limit = base
        for target in range(start + 1, year + 1):
            if target in self.deduction_limits:
                limit = self.deduction_limits[target]
            else:
                limit = max(D(0), limit - deductions.get(target - 1, D(0))) + self.earned_income_addition(target)
        return limit

    def planned_contribution(self, deduction_year: int, fraction: Decimal, policy=None) -> Decimal:
        """Whole-cent contribution for ``deduction_year`` sized as ``fraction`` of remaining eligible room."""
        if not fraction.is_finite() or not 0 <= fraction <= 1:
            raise ValueError("RRSP contribution room_fraction must be between 0 and 1")
        if not fraction:
            return D(0)
        if policy is None:
            policy = self.model.tax_policy_for(self.owner)
        limit = self.deduction_limit_for(deduction_year, policy)
        if limit is None:
            raise ValueError(f"No RRSP deduction limit is available for {deduction_year}")
        already = policy.rrsp_deductions.get(deduction_year, D(0)) if policy is not None else D(0)
        remaining = max(D(0), min(self.available, limit - already))
        return cents(remaining * fraction)

    def forecast_contribution(self, deduction_year: int, payment_year: int, fraction: Decimal) -> Decimal:
        """Quote a scheduled cash request, using the annual cap for additions still unknown."""
        year = self.model.year
        policy = self.model.tax_policy_for(self.owner)
        available = self.available
        limit = self.deduction_limit_for(min(year, deduction_year), policy)
        if limit is None:
            limit = self.deduction_limits.get(deduction_year, D(0))
        for target in range(year + 1, payment_year + 1):
            addition = self.annual_additions.get(
                target,
                max(D(0), self.annual_dollar_limits.get(target, D(0)) - self.pension_adjustments.get(target - 1, D(0))),
            )
            available += addition
            if target <= deduction_year:
                limit = self.deduction_limits.get(
                    target, max(D(0), limit - policy.rrsp_deductions.get(target - 1, D(0))) + addition
                )
        return cents(max(D(0), min(available, limit - policy.rrsp_deductions.get(deduction_year, D(0)))) * fraction)

    def on_year_start(self):
        if self.model.year > self.model.start_year:
            addition = self.earned_income_addition(self.model.year)
            self.computed_additions[self.model.year] = addition
            self.available += addition
        self.opening_by_year[self.model.year] = self.available


class CanadianRetirementAccount(TaxAdvantagedAccount):
    """A resident owner's RRSP or ordinary RRIF, with an explicit direct-transfer election."""

    tax_treatment = TaxTreatment.PRETAX
    is_rmd_eligible = False
    STATS_OWNED = frozenset({"stat_required_min_distrib"})
    STEP_PRIORITY: ClassVar[dict[str, int]] = {"pre_step": -10, "step": -10}

    def __init__(
        self,
        owner,
        *,
        balance: float,
        growth_pct: float | None,
        owner_birth: date,
        convert_at_maturity: bool,
        established_rrif_year: int | None = None,
        opening_rrif_year: tuple[Decimal, Decimal, Decimal] | None = None,
        minimum_age_birth: date | None = None,
        room: RRSPContributionRoom | None = None,
        spousal_contributor=None,
    ):
        if balance < 0:
            raise ValueError("Registered account balance cannot be negative")
        if (owner_birth.year, owner_birth.month) != (owner.birth_year, owner.birth_month):
            raise ValueError("Registered account birth date must match its owner")
        if established_rrif_year is not None and established_rrif_year > owner.model.year:
            raise ValueError("A RRIF cannot have a future establishment year")
        if (
            established_rrif_year is not None
            and established_rrif_year < owner.model.start_year
            and owner.model.start_month != 1
            and opening_rrif_year is None
        ):
            raise ValueError("An existing RRIF requires a January opening to size the full-year minimum")
        if established_rrif_year is None and owner.model.year > owner_birth.year + 71:
            raise ValueError("An opening RRSP is past the owner's maturity year")
        if room is not None and (room.owner is not owner or established_rrif_year is not None):
            raise ValueError("RRSP contribution room must belong to the RRSP owner")
        super().__init__(owner, balance, growth_pct)
        self.room = room
        self.spousal_contributor = spousal_contributor
        self.rrif_since = established_rrif_year
        self.owner_birth = owner_birth
        self.minimum_age_birth = minimum_age_birth or owner_birth
        self.convert_at_maturity = convert_at_maturity
        self.minimum_by_year: dict[int, Decimal] = {}
        self.opening_rrif_year = opening_rrif_year
        self.withdrawals_this_year = D(0)
        self.minimum_paid = 0.0
        self.model.registries.canadian_deferred.register(owner, self)

    @property
    def kind(self) -> str:
        return "RRIF" if self.rrif_since is not None else "RRSP"

    allocation_timings = ()
    draw_source = "canadian_deferred"
    draw_cause = "Canadian registered withdrawal"

    def draw_cash(self, amount: float) -> float:
        return self.distribute(amount)

    def draw_cash_with_withholding(
        self, amount: Decimal, on: date, max_gross: Decimal | None,
    ) -> tuple[Decimal, Decimal]:
        available = _whole_cent_balance(self)
        if max_gross is not None:
            available = min(available, max_gross)
        exempt = self.remaining_minimum(on.year)
        gross = cash_draw_for_target(amount, available, exempt)
        withholding = lump_sum_withholding(gross, exempt)
        if gross:
            _credit_registered_cash(self, None, on, gross, withholding)
        return gross - withholding, gross

    def contribute(self, amount: float, **kwargs) -> float:
        if amount > 0:
            raise ValueError("Use a dated RRSP contribution with an explicit deduction year")
        return 0.0

    def annual_contribution_limit(self) -> float:
        if self.room is None or self.kind != "RRSP":
            return 0.0
        return float(self.room.opening_by_year.get(self.model.year, self.room.available))

    def remaining_contribution_room(self) -> float:
        return float(self.room.available) if self.room is not None and self.kind == "RRSP" else 0.0

    def contribute_from(
        self,
        bank,
        amount: Decimal | None,
        when: date,
        *,
        deduction_year: int,
        pool_cash: bool = False,
        room_fraction: Decimal | None = None,
    ) -> Decimal:
        """Transfer cash and record its elected deduction in the Ontario return."""
        if (amount is None) == (room_fraction is None):
            raise ValueError("Supply either an explicit RRSP contribution amount or room_fraction")
        contributor = bank.owner
        spousal = contributor is not self.owner
        if spousal and (contributor is not self.spousal_contributor or contributor is not self.owner.spouse
                        or self.owner not in self.model.ontario_taxpayers):
            raise ValueError("Spousal contributions require the designated contributor and two Ontario spouses")
        if bank not in contributor.usable_bank_accounts or bank.reserve:
            raise ValueError("RRSP contributions require the contributor's available bank cash")
        room = getattr(contributor, "rrsp_room", None) if spousal else self.room
        if (when.year, when.month) != (self.model.year, self.model.month):
            raise ValueError("Record the RRSP contribution in its cash month")
        if (
            self.kind != "RRSP"
            or room is None
            or room.owner is not contributor
            or when.year > self.owner_birth.year + 71
        ):
            raise ValueError("The contribution needs an eligible RRSP with owner-level room")
        policy = self.model.tax_policy_for(contributor)
        if policy is None or getattr(policy, "owner", None) is not contributor:
            raise ValueError("RRSP deductions require the owner's Ontario return policy")
        if room_fraction is not None:
            from ..tax.rrsp import check_deduction_date

            check_deduction_date(when, deduction_year)
            amount = room.planned_contribution(deduction_year, room_fraction, policy)
            if not amount:
                return D(0)
        assert amount is not None
        if not amount.is_finite() or amount <= 0 or amount != cents(amount):
            raise ValueError("The contribution must be a positive whole-cent amount")
        if amount > room.available:
            raise ValueError("The RRSP contribution exceeds the owner's available contribution room")
        if not pool_cash and amount > D(str(bank.balance)):
            raise ValueError("Insufficient settled cash for the RRSP contribution")
        deduction, revised_tax = policy.prepare_rrsp_deduction(when, deduction_year, amount, room)
        if pool_cash:
            from .bank import fund_from_owned_banks

            fund_from_owned_banks(bank, amount, on=when)
        with self.model.ledger.caused_by(f"RRSP contribution for {deduction_year} deduction"):
            bank.withdraw(float(amount))
            self._post_contribution(float(amount), from_account=bank)
        if spousal:
            policy.spousal_activity.contribute(when.year, amount)
        room.available -= amount
        policy.record_rrsp_deduction(deduction_year, deduction, revised_tax)
        return amount

    def on_year_start(self):
        year = self.model.year
        if year == self.model.start_year and self.opening_rrif_year is not None:
            minimum, paid, withdrawn = self.opening_rrif_year
            self.minimum_by_year[year] = minimum
            self.minimum_paid = float(paid)
            self.withdrawals_this_year = withdrawn
            return
        applies = self.rrif_since is not None and self.rrif_since < year
        minimum = D(0)
        if applies:
            age = age_on(self.minimum_age_birth, date(year, 1, 1))
            minimum = cents(D(str(self.balance)) * rrif_factor(age))
        self.minimum_by_year[year] = minimum
        self.withdrawals_this_year = D(0)
        self.minimum_paid = 0.0

    def withdrawal_buckets(self, source: str):
        if source != "pretax":
            return ()
        return (WithdrawalBucket(
            3, self.balance, self.draw_cash, self.draw_cause, 1.0, withhold=True,
        ),)

    def remaining_minimum(self, year: int) -> Decimal:
        return max(D(0), self.minimum_by_year.get(year, D(0)) - cents(self.withdrawals_this_year))

    def funding_quotes(self, when, rates):
        gross = Decimal(str(self.balance))
        minimum = min(gross, self.remaining_minimum(when.year))
        discretionary = gross - minimum
        fraction = 1.0
        if discretionary > 0 and rates.registered_withholding:
            fraction -= float(lump_sum_withholding(discretionary) / discretionary)
        cost = rates.deferred_cost(self.expected_growth_rate)
        return (FundingQuote("pretax", float(minimum), 0.0),
                FundingQuote("pretax", float(discretionary), cost, fraction))

    def distribute(self, amount: float, *, source: str = "registered withdrawal", penalize: bool = False) -> float:
        actual = FinancialAccount.withdraw(self, amount)
        if actual > 0:
            contributor = self.spousal_contributor
            if contributor is not None and contributor is self.owner.spouse and not contributor.is_deceased:
                policy = self.model.tax_policy_for(contributor)
                excess = max(D(0), cents(D(str(actual))) - self.remaining_minimum(self.model.year))
                policy.spousal_activity.withdraw(self.model.year, self.kind, excess)
            self.withdrawals_this_year += D(str(actual))
            self.person.income.add(IncomeType.PRETAX_DISTRIBUTION, actual, source=f"{self.kind} {source}")
        return actual

    def pre_step(self):
        year = self.model.year
        target = cents(self.minimum_by_year[year] * self.model.month / 12)
        payment = self.distribute(float(max(D(0), target - self.withdrawals_this_year)), source="minimum")
        if payment:
            self.person.receive_cash(payment, kind=FlowKind.RMD, from_account=self, cause=f"{year} RRIF minimum")
            self.stat_required_min_distrib = snap_money(self.stat_required_min_distrib + payment)
            self.minimum_paid += payment

    def on_year_end(self):
        super().on_year_end()
        if self.minimum_paid:
            self.model.event_log.add(Event(EventKind.RMD, person=self.person, amount=self.minimum_paid, account=self))
        if self.rrif_since is None and self.model.year == self.owner_birth.year + 71:
            if not self.convert_at_maturity:
                raise ValueError("Choose a supported RRSP maturity action before year end")
            # Direct transfer: reclassify the same balance, with no bank payment or taxable distribution.
            self.rrif_since = self.model.year


class TFSAContributionRoom(LifeModelAgent):
    """One owner's room, shared across all of their TFSAs."""

    def __init__(self, owner, *, opening_room: Decimal, annual_limits: Mapping[int, Decimal]):
        if opening_room < 0 or any(value < 0 for value in annual_limits.values()):
            raise ValueError("TFSA contribution room and dollar limits cannot be negative")
        super().__init__(owner.model)
        self.owner = owner
        self.available = opening_room
        self.annual_limits = dict(annual_limits)
        self.restore_next_year = D(0)
        self.opening_by_year: dict[int, Decimal] = {}

    def on_year_start(self):
        year = self.model.year
        if year != self.model.start_year:
            if year not in self.annual_limits:
                raise ValueError(f"Supply a TFSA dollar limit for {year}")
            self.available += self.annual_limits[year] + self.restore_next_year
            self.restore_next_year = D(0)
        self.opening_by_year[year] = self.available


class CanadianTFSA(TaxAdvantagedAccount):
    """Tax-free withdrawals and a shared owner-level contribution limit."""

    draw_source = "tax_free"
    draw_cause = "TFSA withdrawal"
    allocation_timings = ("month_end", "year_start")

    def allocation_capacity(self, when: date) -> float:
        return self.remaining_contribution_room()

    limit_group = "tfsa"
    STEP_PRIORITY: ClassVar[dict[str, int]] = {"step": -10}

    def __init__(self, owner, *, balance: float, growth_pct: float | None, room: TFSAContributionRoom):
        if room.owner is not owner or balance < 0:
            raise ValueError("TFSA requires a nonnegative balance and its owner's shared room")
        super().__init__(owner, balance, growth_pct)
        self.room = room
        self.model.registries.tfsas.register(owner, self)

    def annual_contribution_limit(self) -> float:
        return float(self.room.opening_by_year.get(self.model.year, self.room.available))

    def remaining_contribution_room(self) -> float:
        return float(self.room.available)

    def contribute(self, amount: float, **kwargs) -> float:
        actual = super().contribute(amount, **kwargs)
        self.room.available -= D(str(actual))
        return actual

    def contribute_from(self, bank, amount: Decimal) -> bool:
        if bank.owner is not self.owner:
            raise ValueError("The contribution cash must belong to the TFSA owner")
        if not D(0) < amount <= min(self.room.available, D(str(bank.balance))):
            return False
        bank.withdraw(float(amount))
        self.contribute(float(amount), from_account=bank)
        return True

    def funding_quotes(self, when, rates):
        return (FundingQuote("tax_free", self.balance, self.expected_growth_rate),)

    def withdraw(self, amount: float) -> float:
        actual = TaxAdvantagedAccount.withdraw(self, amount)
        self.room.restore_next_year += cents(D(str(actual)))
        return actual

    @property
    def is_useable(self) -> bool:
        return True

    def tax_free_withdrawable(self) -> float:
        return self.balance
