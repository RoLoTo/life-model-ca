"""Ontario CCPC corporate tax by fiscal period (2026 rate vintage)."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import cache
from importlib.resources import files

import yaml
from pydantic import BaseModel, ConfigDict

from .payroll import cents

D = Decimal
ONTARIO_RATE_CHANGE = date(2026, 7, 1)


@dataclass(frozen=True)
class CorporateTax:
    eligible_income: Decimal
    federal: Decimal
    ontario: Decimal

    @property
    def total(self) -> Decimal:
        return self.federal + self.ontario


class InterestTaxRates(BaseModel):
    """Ontario CCPC planning rates and thresholds (2026 rate vintage)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    federal_small_business: Decimal
    federal_general: Decimal
    federal_after_abatement: Decimal
    federal_refundable_surtax: tuple[int, int]
    federal_refundable_portion: tuple[int, int]
    ontario_small_business_before_2026_07: Decimal
    ontario_small_business_from_2026_07: Decimal
    ontario_general: Decimal
    small_business_limit: Decimal
    passive_income_threshold: Decimal
    passive_income_phaseout_span: Decimal
    non_capital_loss_carryforward_years: int
    noneligible_dividend_refund: tuple[int, int]


@cache
def _interest_tax_rates() -> InterestTaxRates:
    path = files("life_model.config").joinpath("data", "corporate_interest_tax.yaml")
    return InterestTaxRates.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def non_capital_loss_carryforward_years() -> int:
    return _interest_tax_rates().non_capital_loss_carryforward_years


def _ontario_small_business_rate(*, start: date, end: date, rates: InterestTaxRates) -> Decimal:
    if start > end:
        raise ValueError("Fiscal period start must not follow fiscal period end")
    if start < date(2025, 1, 1):
        raise ValueError("Supply a corporate rate assumption for a fiscal period before the 2025 rate data")
    if end < ONTARIO_RATE_CHANGE:
        return rates.ontario_small_business_before_2026_07
    if start >= ONTARIO_RATE_CHANGE:
        return rates.ontario_small_business_from_2026_07
    days = (end - start).days + 1
    new_days = (end - ONTARIO_RATE_CHANGE).days + 1
    old_days = days - new_days
    return (
        old_days * rates.ontario_small_business_before_2026_07
        + new_days * rates.ontario_small_business_from_2026_07
    ) / days


def ontario_small_business(eligible_income: Decimal, *, start: date, end: date) -> CorporateTax:
    """Calculate tax on active business income using Ontario CCPC small-business and general rates."""
    rates = _interest_tax_rates()
    ontario_rate = _ontario_small_business_rate(start=start, end=end, rates=rates)
    income = max(D(0), eligible_income)
    sbd_base = min(income, rates.small_business_limit)
    general_base = max(D(0), income - sbd_base)
    federal = cents(sbd_base * rates.federal_small_business + general_base * rates.federal_general)
    ontario = cents(sbd_base * ontario_rate + general_base * rates.ontario_general)
    return CorporateTax(income, federal, ontario)


def ontario_small_business_2026(eligible_income: Decimal) -> CorporateTax:
    """Calculate the 2026 calendar-year small-business corporate tax."""
    return ontario_small_business(eligible_income, start=date(2026, 1, 1), end=date(2026, 12, 31))


@dataclass(frozen=True)
class InterestTax:
    taxable_interest: Decimal
    federal: Decimal
    ontario: Decimal
    refundable: Decimal

    @property
    def total(self) -> Decimal:
        return self.federal + self.ontario


def ontario_ccpc_interest_tax(interest: Decimal, operating_profit: Decimal) -> InterestTax:
    """Tax domestic interest after any current-year active operating loss."""
    rates = _interest_tax_rates()
    taxable = max(D(0), interest + min(D(0), operating_profit))
    extra_n, extra_d = rates.federal_refundable_surtax
    refundable_n, refundable_d = rates.federal_refundable_portion
    federal = cents(taxable * rates.federal_after_abatement + taxable * extra_n / extra_d)
    provincial = cents(taxable * rates.ontario_general)
    refundable = cents(taxable * refundable_n / refundable_d)
    return InterestTax(taxable, federal, provincial, refundable)


@dataclass(frozen=True)
class CorporateAssessment:
    """Annual Ontario CCPC corporate income-tax assessment."""

    taxable_income: Decimal
    taxable_active: Decimal
    taxable_interest: Decimal
    passive_income: Decimal
    gift_deduction: Decimal
    non_capital_loss_used: Decimal
    non_capital_loss_created: Decimal
    federal_business_limit: Decimal
    ontario_business_limit: Decimal
    federal_small_business_base: Decimal
    federal_general_base: Decimal
    ontario_small_business_base: Decimal
    active_federal: Decimal
    active_ontario: Decimal
    interest_federal: Decimal
    interest_ontario: Decimal
    active_override_tax: Decimal | None
    refundable: Decimal

    @property
    def total(self) -> Decimal:
        if self.active_override_tax is not None:
            return self.active_override_tax + self.interest_federal + self.interest_ontario
        return self.active_federal + self.active_ontario + self.interest_federal + self.interest_ontario


def federal_business_limit_after_passive_grind(
    business_limit: Decimal, prior_year_passive_income: Decimal
) -> Decimal:
    """ITA s. 125(5.1)(b) / T2 Schedule 7 passive-income reduction to the federal business limit."""
    rates = _interest_tax_rates()
    base = max(D(0), business_limit)
    excess = max(D(0), prior_year_passive_income - rates.passive_income_threshold)
    if not base or not excess:
        return base
    reduction = min(base, cents(base * excess / rates.passive_income_phaseout_span))
    return max(D(0), base - reduction)


def ontario_ccpc_tax(
    operating_profit: Decimal,
    interest: Decimal,
    *,
    start: date,
    end: date,
    gifts: Decimal = D(0),
    available_non_capital_losses: Decimal = D(0),
    prior_year_passive_income: Decimal = D(0),
    business_limit: Decimal | None = None,
    active_rate_override_pct: Decimal | None = None,
) -> CorporateAssessment:
    """Assess Ontario CCPC Part I federal and Ontario corporate tax for one fiscal period.

    Applies ITA s. 110.1 (75% net-income charitable gift limit), s. 111(1)(a) (non-capital loss
    carryforward), s. 125(1) and s. 125(5.1)(b) (federal SBD limit and prior-year AAII passive-income
    reduction), s. 123.3 and s. 129(3) (CCPC refundable investment tax), s. 123.4 (federal general
    rate reduction), and Ontario Taxation Act, 2007 s. 31 / CRA T2 Schedule 500 (Ontario SBD without
    the federal passive-income grind).
    """
    rates = _interest_tax_rates()
    base_limit = rates.small_business_limit if business_limit is None else max(D(0), business_limit)
    abi = max(D(0), operating_profit)
    aii = max(D(0), interest)
    net_income = operating_profit + aii

    if net_income <= 0:
        loss_created = cents(-net_income) if net_income < 0 else D(0)
        fed_limit = federal_business_limit_after_passive_grind(base_limit, prior_year_passive_income)
        return CorporateAssessment(
            taxable_income=D(0),
            taxable_active=D(0),
            taxable_interest=D(0),
            passive_income=aii,
            gift_deduction=D(0),
            non_capital_loss_used=D(0),
            non_capital_loss_created=loss_created,
            federal_business_limit=fed_limit,
            ontario_business_limit=base_limit,
            federal_small_business_base=D(0),
            federal_general_base=D(0),
            ontario_small_business_base=D(0),
            active_federal=D(0),
            active_ontario=D(0),
            interest_federal=D(0),
            interest_ontario=D(0),
            active_override_tax=D(0) if active_rate_override_pct is not None else None,
            refundable=D(0),
        )

    gift_deduction = min(max(D(0), gifts), cents(net_income * D(".75")))
    loss_used = min(max(D(0), available_non_capital_losses), max(D(0), net_income - gift_deduction))
    taxable_income = max(D(0), net_income - gift_deduction - loss_used)
    fed_limit = federal_business_limit_after_passive_grind(base_limit, prior_year_passive_income)

    if active_rate_override_pct is not None:
        if start > end:
            raise ValueError("Fiscal period start must not follow fiscal period end")
        deductions = gift_deduction + loss_used
        interest_deductions = min(deductions, max(D(0), aii + min(D(0), operating_profit)))
        taxable_active = max(D(0), abi - (deductions - interest_deductions))
        taxable_interest = max(D(0), taxable_income - taxable_active)
        active_override_tax = cents(taxable_active * active_rate_override_pct / 100)
        passive = ontario_ccpc_interest_tax(taxable_interest, D(0)) if taxable_interest else InterestTax(D(0), D(0), D(0), D(0))
        return CorporateAssessment(
            taxable_income=taxable_income,
            taxable_active=taxable_active,
            taxable_interest=taxable_interest,
            passive_income=aii,
            gift_deduction=gift_deduction,
            non_capital_loss_used=loss_used,
            non_capital_loss_created=D(0),
            federal_business_limit=fed_limit,
            ontario_business_limit=base_limit,
            federal_small_business_base=D(0),
            federal_general_base=D(0),
            ontario_small_business_base=D(0),
            active_federal=D(0),
            active_ontario=D(0),
            interest_federal=passive.federal,
            interest_ontario=passive.ontario,
            active_override_tax=active_override_tax,
            refundable=passive.refundable,
        )

    ontario_small_rate = _ontario_small_business_rate(start=start, end=end, rates=rates)
    fed_sbd_base = min(abi, taxable_income, fed_limit)
    taxable_interest = min(aii, max(D(0), taxable_income - fed_sbd_base))
    fed_general_base = max(D(0), taxable_income - fed_sbd_base - taxable_interest)
    taxable_active = fed_sbd_base + fed_general_base

    active_federal = cents(
        fed_sbd_base * rates.federal_small_business + fed_general_base * rates.federal_general
    )
    extra_n, extra_d = rates.federal_refundable_surtax
    refundable_n, refundable_d = rates.federal_refundable_portion
    interest_federal = (
        cents(taxable_interest * rates.federal_after_abatement + taxable_interest * extra_n / extra_d)
        if taxable_interest
        else D(0)
    )
    total_federal = active_federal + interest_federal
    refundable = (
        min(cents(taxable_interest * refundable_n / refundable_d), total_federal)
        if taxable_interest
        else D(0)
    )

    on_sbd_base = min(abi, taxable_income, base_limit)
    on_general_base = max(D(0), taxable_income - on_sbd_base)
    on_interest_portion = min(taxable_interest, on_general_base)
    on_general_active_portion = on_general_base - on_interest_portion
    active_ontario = cents(
        on_sbd_base * ontario_small_rate + on_general_active_portion * rates.ontario_general
    )
    interest_ontario = cents(on_interest_portion * rates.ontario_general) if on_interest_portion else D(0)

    return CorporateAssessment(
        taxable_income=taxable_income,
        taxable_active=taxable_active,
        taxable_interest=taxable_interest,
        passive_income=aii,
        gift_deduction=gift_deduction,
        non_capital_loss_used=loss_used,
        non_capital_loss_created=D(0),
        federal_business_limit=fed_limit,
        ontario_business_limit=base_limit,
        federal_small_business_base=fed_sbd_base,
        federal_general_base=fed_general_base,
        ontario_small_business_base=on_sbd_base,
        active_federal=active_federal,
        active_ontario=active_ontario,
        interest_federal=interest_federal,
        interest_ontario=interest_ontario,
        active_override_tax=None,
        refundable=refundable,
    )


def noneligible_dividend_refund(dividends_paid: Decimal, nerdtoh: Decimal) -> Decimal:
    numerator, denominator = _interest_tax_rates().noneligible_dividend_refund
    return min(nerdtoh, cents(dividends_paid * numerator / denominator))
