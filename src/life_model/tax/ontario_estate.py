"""Death-date appraisals and post-death Ontario estate assessments."""

from calendar import monthrange
from datetime import date, timedelta
from decimal import ROUND_CEILING, Decimal

from ..account.bank import BankAccount
from ..account.brokerage import BrokerageAccount
from ..account.private_shares import PrivateShareHolding
from ..housing.home import Home
from ..ledger import FlowKind
from ..lifeevents import LifeEvent
from .ontario import bracket_tax, money


def appraised_positions(owner, appraisals, spouse, on):
    """Match the inventory before applying an appraisal or transferring title."""
    model = owner.model
    positions = [
        (item, "rental_no_cca" if item.ontario_rental else "personal_residence")
        for item in owner.homes
        if not item.sold
    ]
    positions += [(corp, "corporate_shares") for corp in owner.corporations]
    positions += [(item, "private_shares") for item in owner.accounts if isinstance(item, PrivateShareHolding)]
    for registry, kind in (
        (model.registries.bank_accounts, "joint_bank"),
        (model.registries.brokerage_accounts, "joint_brokerage"),
    ):
        positions.extend(
            (item, kind)
            for item in registry.get_all_items()
            if item.joint_owner is not None and owner in (item.owner, item.joint_owner)
        )

    required = {getattr(item, "spec_id", None) for item, _ in positions}
    if required != set(appraisals):
        raise ValueError(
            f"Provide death_properties for exactly the owned real, corporate, private and joint holdings: {required}"
        )
    result = {}
    residences = 0
    for item, kind in positions:
        facts = appraisals[item.spec_id]
        if owner._designated_beneficiary(item) is not None:
            raise ValueError("Appraised positions require a residual transfer or spousal survivorship")
        if facts.on != on or facts.kind != kind:
            raise ValueError(f"Death appraisal for {item.spec_id} must cover its holding type on {on}")
        if facts.treatment == "spouse_rollover" and spouse is None:
            raise ValueError("An elected spousal rollover needs a living eligible spouse")
        if kind.startswith("joint_"):
            other = item.owner if item.joint_owner is owner else item.joint_owner
            if other is not spouse:
                raise ValueError("Joint death transfers require a surviving spousal co-owner")
            if facts.market_value != money(Decimal(str(item.balance))):
                raise ValueError("Joint appraisal must reconcile to the native death-date statement")
            if isinstance(item, BrokerageAccount) and facts.adjusted_cost_base != money(Decimal(str(item.cost_basis))):
                raise ValueError("Joint brokerage ACB must reconcile to the native lots")
        if isinstance(item, Home) and not facts.market_value:
            raise ValueError("Home appraisal must be positive")
        if isinstance(item, PrivateShareHolding) and (
            item.pending_quantity or (not item.issued_quantity and (facts.market_value or facts.adjusted_cost_base))
        ):
            raise ValueError("A private-share appraisal requires settled shares for the stated value and basis")
        if kind == "rental_no_cca" and facts.market_value < facts.adjusted_cost_base:
            raise ValueError("For a rental loss supply separate land/building and depreciable-class facts externally")
        if facts.treatment == "full_principal_residence":
            residences += 1
        result[item] = facts
    if residences > 1:
        raise ValueError("Overlapping full principal residence designations require ownership-year facts")
    return result


def disposition_gain(facts):
    if facts.treatment != "market_value":
        return Decimal(0)
    gain = (facts.market_value - facts.adjusted_cost_base) * facts.beneficial_fraction
    return max(Decimal(0), gain) if facts.kind == "personal_residence" else gain


def transfer_appraisals(positions, on, inheritor):
    for item, facts in positions.items():
        basis = facts.adjusted_cost_base if facts.treatment == "spouse_rollover" else facts.market_value
        if isinstance(item, Home):
            item.record_market_value(facts.market_value, on=on)
            item.cost_basis = float(basis)
            item.total_improvements = 0.0
        elif isinstance(item, PrivateShareHolding):
            delta = float(facts.market_value) - item.balance
            item.model.ledger.post(
                delta,
                FlowKind.GROWTH,
                to_account=item,
                source="private share appraisal",
                cause=f"Death-date valuation on {on}",
            )
            item.balance = float(facts.market_value)
            if item.issued_quantity:
                item.cad_price = facts.market_value / item.issued_quantity
            item.pool.cad_basis = basis
        elif isinstance(item, BrokerageAccount):
            if facts.treatment != "spouse_rollover":
                item.step_up_basis_at_death(float(facts.beneficial_fraction))
        elif not isinstance(item, BankAccount):
            # The appraisal values the deceased's shares. The corporation retains its own assets and liabilities.
            item.shareholder_basis = basis
            registry = item.model.registries.corporations
            registry.unregister(item.shareholder, item)
            registry.register(inheritor, item)
            item.shareholder = inheritor


def anniversary(day, years=1):
    year = day.year + years
    return date(year, day.month, min(day.day, monthrange(year, day.month)[1]))


def next_weekday(day):
    if day.weekday() >= 5:
        return day + timedelta(days=7 - day.weekday())
    return day


def validate_periods(periods, death):
    start = death
    cessation = anniversary(death, 3)
    ordinary = False
    for index, period in enumerate(periods):
        end = period.year_end
        if period.final_distribution and index + 1 < len(periods):
            raise ValueError("The estate cannot have a T3 fiscal period after its final distribution")
        regular_gre = period.status == "graduated_rate_estate" and end != cessation and not period.final_distribution
        if index and regular_gre and end != anniversary(periods[index - 1].year_end):
            raise ValueError("A GRE requires the same fiscal year-end until its final distribution or loss of status")
        if not start <= end <= anniversary(start) - (timedelta(0) if start == death else timedelta(days=1)):
            raise ValueError("Supply consecutive estate fiscal periods of no more than twelve months after death")
        if period.status == "graduated_rate_estate":
            if ordinary or end > cessation:
                raise ValueError("GRE treatment requires designation from the first return and expires at 36 months")
        else:
            if start != death and not ordinary and start != cessation + timedelta(days=1):
                raise ValueError("Changing GRE status before 36 months requires explicit cessation facts")
            ordinary = True
        start = end + timedelta(days=1)


def schedule_t3(policy, pending):
    estate, death, period = pending.estate, pending.death_on, pending.period
    end = period.year_end
    if end < death or (period.status == "graduated_rate_estate" and end > anniversary(death, 3)):
        raise ValueError("The pending T3 fiscal year-end must fit the estate's dates and tax status")
    if any(
        other.period.year_end == end
        and other.estate_id == pending.estate_id
        and (pending.estate_id is not None or other.estate == estate)
        for other in policy.pending_estate_t3
    ):
        raise ValueError("Duplicate estate T3 fiscal year-end")
    policy.pending_estate_t3.append(pending)
    if end.year <= policy.owner.model.end_year:
        policy.schedule.add(
            LifeEvent(
                end.year,
                f"Assess T3 for {estate} to {end}",
                assess_t3,
                policy,
                pending,
                month=end.month,
                day=end.day,
                stage="post_step",
            )
        )


def assess_t3(policy, pending):
    from .ontario_policy import OntarioOpeningTax

    estate, period = pending.estate, pending.period
    end = period.year_end
    rates = policy.income_tax_rates(end.year)
    taxable = period.retained_interest + money(period.net_capital_gain / 2)
    if period.status == "graduated_rate_estate":
        federal = bracket_tax(taxable, rates.federal_brackets)
        provincial = bracket_tax(taxable, rates.ontario_brackets)
        provincial += sum(rate * max(0, provincial - threshold) for threshold, rate in rates.ontario_surtax)
    else:
        federal = taxable * rates.federal_brackets[-1][1]
        provincial = taxable * Decimal(".2053")
    due = next_weekday(end + timedelta(days=90))
    balance = money(federal) + money(provincial)
    details = {
        "year_end": end.isoformat(),
        "status": period.status,
        "taxable_income": str(taxable),
        "federal": str(money(federal)),
        "ontario": str(money(provincial)),
    }
    record = OntarioOpeningTax(
        end.year, due, balance, estate=estate, estate_id=pending.estate_id, return_type="T3", t3_assessment=details,
    )
    policy.pending_estate_t3.remove(pending)
    policy.inherited_tax_balances.append(record)
    policy._post_balance_change(Decimal(0), balance, f"Estate T3 accrued for {estate} to {end}")
    if due.year <= policy.owner.model.end_year:
        policy.schedule.add(
            LifeEvent(
                due.year,
                f"Settle T3 for {estate} to {end}",
                policy.settle_balance,
                record,
                month=due.month,
                day=due.day,
            )
        )


def accrue_estate_administration_tax(policy, death, certificate):
    from .ontario_policy import OntarioOpeningTax

    amount = (max(0, certificate.probate_value - 50_000) / Decimal(1000)).to_integral_value(rounding=ROUND_CEILING) * 15
    when = certificate.application_date
    estate = policy.owner.name
    record = OntarioOpeningTax(
        death.year, when, amount, estate=estate, estate_id=policy.owner.spec_id,
        return_type="Ontario estate administration tax",
    )
    policy.inherited_tax_balances.append(record)
    policy._post_balance_change(
        Decimal(0),
        amount,
        f"Ontario estate administration tax accrued for {estate}",
        authority="Ontario Minister of Finance",
    )
    if when.year <= policy.owner.model.end_year:
        policy.schedule.add(
            LifeEvent(
                when.year,
                f"Pay Ontario estate administration tax for {estate}",
                policy.settle_balance,
                record,
                month=when.month,
                day=when.day,
            )
        )


def accrue_optional_returns(policy, death, final_due):
    """Project an independently assessed balance after reconciling its sources to the deceased's books."""
    from .ontario_policy import OntarioOpeningTax

    occupied = {entry.source for entry in policy.owner.income.entries}
    for name in policy.ACTIVITY_BOOKS:
        occupied.update(source for (year, source) in getattr(policy, name) if year == death.year)
    returns = set()
    for facts in policy.optional_t1_assessments:
        if facts.return_type in returns:
            raise ValueError("Provide one assessment per optional T1 election")
        returns.add(facts.return_type)
        if len(set(facts.source_ids)) != len(facts.source_ids) or occupied.intersection(facts.source_ids):
            raise ValueError("Optional T1 income source IDs must be unique and excluded from other returns")
        occupied.update(facts.source_ids)
        if facts.previous_fiscal_end and not (
            facts.previous_fiscal_end.year == death.year and facts.previous_fiscal_end < death
        ):
            raise ValueError("The prior business or other GRE year-end must be earlier in the death year")
        if facts.final_notice_on and facts.final_notice_on < death:
            raise ValueError("The final assessment notice cannot precede the death")
        if facts.settles_on < death or (facts.balance > 0 and facts.settles_on > next_weekday(final_due)):
            raise ValueError(
                "Optional T1 payments must be between death and the final payment date; late charges need separate facts"
            )
    for facts in policy.optional_t1_assessments:
        when = facts.settles_on
        estate = policy.owner.name
        filing_deadline = final_due
        if facts.final_notice_on:
            filing_deadline = max(anniversary(death), facts.final_notice_on + timedelta(days=90))
        elif facts.eligible_self_employment_extension:
            filing_deadline = max(date(death.year + 1, 6, 15), final_due)
        record = OntarioOpeningTax(
            death.year,
            when,
            facts.balance,
            estate=estate,
            estate_id=policy.owner.spec_id,
            return_type=facts.return_type,
            optional_assessment=facts.model_dump(mode="json"),
            filing_deadline=next_weekday(filing_deadline),
        )
        policy.inherited_tax_balances.append(record)
        policy._post_balance_change(Decimal(0), facts.balance, f"{facts.return_type} accrued for {estate}")
        if when.year <= policy.owner.model.end_year:
            policy.schedule.add(
                LifeEvent(
                    when.year,
                    f"Settle {facts.return_type} for {estate}",
                    policy.settle_balance,
                    record,
                    month=when.month,
                    day=when.day,
                )
            )
