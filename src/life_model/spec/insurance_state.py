"""Opening facts for policy, healthcare and income continuity between simulated months."""

from dataclasses import asdict
from random import Random

from ..insurance.general_insurance import ClaimStatus, InsuranceClaim
from ..model import month_index, parse_year_month
from ..tax.income import IncomeEntry, IncomeType
from ..tax.payments import TaxPayments
from . import schema as s


def policy_opening(policy):
    claim = policy.disability_claim
    if claim is not None:
        start, benefit = claim
        first_year, first_month = divmod(start, 12)
        claim = (f"{first_year}-{first_month + 1:02d}", benefit)
    return s.PolicyOpening(
        issue_year=policy.policy_start_year,
        premium_annual=policy.annual_premium,
        active=policy.is_active,
        premium_review_year=policy.premium_review_year,
        last_premium_paid=getattr(policy, "premium_paid_year", None),
        claims_this_year=policy.claims_this_year,
        claims=[s.InsuranceClaimRecord(**{**vars(c), "status": c.status.name.lower()}) for c in policy.claims_history],
        premiums_paid=policy.stat_premiums_paid,
        disability_benefits_paid=policy.stat_disability_benefits,
        disability_benefit=claim,
        marketplace_months=policy.ptc_months if policy.model.month != 1 else {},
        estimated_advance=policy._advance_estimate,
    )


def restore_policy(policy, opening):
    if opening is None:
        return
    policy.has_opening = True
    policy.policy_start_year = opening.issue_year
    policy.annual_premium = opening.premium_annual
    policy.is_active = opening.active
    policy.premium_review_year = opening.premium_review_year
    if opening.last_premium_paid is not None:
        policy.premium_paid_year = opening.last_premium_paid
    policy.claims_this_year = opening.claims_this_year
    for row in opening.claims:
        claim = InsuranceClaim(row.claim_id, row.amount, row.description, row.claim_date, row.deductible)
        claim.status = ClaimStatus[row.status.upper()]
        claim.payout_amount = row.payout_amount
        claim.settlement_date = row.settlement_date
        policy.claims_history.append(claim)
    policy.stat_claims_filed = len(policy.claims_history)
    policy.stat_claims_paid_out = sum(row.payout_amount for row in opening.claims)
    policy.stat_deductibles_paid = sum(row.deductible for row in opening.claims if row.payout_amount > 0)
    policy.stat_premiums_paid = opening.premiums_paid
    policy.stat_disability_benefits = opening.disability_benefits_paid
    if opening.disability_benefit is not None:
        start, benefit = opening.disability_benefit
        policy.disability_claim = (month_index(*parse_year_month(start)), benefit)
    policy.ptc_months = dict(opening.marketplace_months)
    policy._advance_estimate = opening.estimated_advance


def care_opening(care):
    mid_year = care.model.month != 1
    return s.CareOpening(
        months_remaining=care.care_months_remaining if care.in_care else 0,
        setting=care.setting.name if care._setting is not None or care.in_care else None,
        episode_starts=care.episode_starts,
        months_total=care.care_months_total,
        pending_costs=care._months_this_year if mid_year else [],
        gross_charged=care._gross_charged_total,
        net_cost_ytd=care.stat_medical_costs if mid_year else 0,
        medicaid_paid_ytd=care.medicaid_paid_this_year if mid_year else 0,
        prior_month_income=care._last_month_income,
        prior_month_spouse_income=care._last_spouse_income,
        random_state=care._stream.getstate() if care._stream is not None else None,
    )


def restore_care(care, opening):
    if opening is None:
        return
    care.has_opening = True
    care.in_care = opening.months_remaining > 0
    care.care_months_remaining = opening.months_remaining
    if opening.setting is not None:
        care._setting = care._setting_named(opening.setting)
        if care._setting is None:
            raise ValueError(f"Unknown opening long-term care setting {opening.setting!r}")
    care.episode_starts = list(opening.episode_starts)
    care.episodes_started = len(care.episode_starts)
    care.care_months_total = opening.months_total
    care._months_this_year = list(opening.pending_costs)
    care._gross_charged_total = opening.gross_charged
    care.stat_medical_costs = opening.net_cost_ytd
    care.medicaid_paid_this_year = opening.medicaid_paid_ytd
    care._last_month_income = opening.prior_month_income
    care._last_spouse_income = opening.prior_month_spouse_income
    if opening.random_state is not None:
        care._stream = Random()
        care._stream.setstate(opening.random_state)


def income_opening(person):
    income = person.income
    payments = person.tax_payments.get(person.model.year)
    opening = s.USIncomeOpening(
        entries=[s.OpeningIncomeEntry(**{**asdict(entry), "income_type": entry.income_type.value})
                 for entry in income.entries],
        penalties=income.penalties_by_source,
        amt_adjustments=income.amt_adjustments,
        dependent_care_benefits=income.dependent_care_benefits,
        payments=s.OpeningTaxPayments(**asdict(payments)) if payments is not None else None,
        hsa_reimbursed_ytd=person.hsa_medical_reimbursed,
        agi_history=person.agi_history,
    )
    return opening if opening.model_dump(exclude_defaults=True) else None


def restore_income(person, opening):
    if opening is None:
        return
    for entry in opening.entries:
        fields = entry.model_dump()
        fields["income_type"] = IncomeType(entry.income_type)
        person.income.entries.append(IncomeEntry(**fields))
    person.hsa_medical_reimbursed = opening.hsa_reimbursed_ytd
    person.income.penalties_by_source = dict(opening.penalties)
    person.income.amt_adjustments = dict(opening.amt_adjustments)
    person.income.dependent_care_benefits = opening.dependent_care_benefits
    person.agi_history = dict(opening.agi_history)
    if opening.payments is not None:
        person.tax_payments[person.model.year] = TaxPayments(**opening.payments.model_dump())
