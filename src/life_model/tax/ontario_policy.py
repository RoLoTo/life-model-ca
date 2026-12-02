"""Connect the Ontario retirement-income tax rule to cash, dates and the native ledger."""

from calendar import monthrange
from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import Decimal

from ..canada.rates import CPP_EXEMPTION, OntarioRates, ontario_rates, project_ontario_income_tax_rates
from ..ledger import FlowKind
from ..lifeevents import LifeEvent, LifeEvents
from .canadian_employment import EmploymentIncome
from .canadian_equity import OptionExercise, ShareDisposition
from .foreign_cash import ForeignCashTaxPool
from .income import IncomeType
from .ontario import (
    AMT_CARRYFORWARD_YEARS,
    OntarioTax,
    income_tax,
    money,
    taxable_eligible_dividends,
    taxable_noneligible_dividends,
)
from .ontario_estate import appraised_positions, disposition_gain, schedule_t3, transfer_appraisals, validate_periods
from .ontario_statement import EIBenefits, OntarioTaxStatement, OptionIncome
from .payments import payments_of
from .rrsp import check_deduction_date
from .spousal_rrsp import SpousalRRSPBook
from .tax import TaxesDue

D = Decimal
_ZERO = D(0)
_CAPITAL_GAIN_TYPES = (IncomeType.SHORT_TERM_CAPITAL_GAIN, IncomeType.LONG_TERM_CAPITAL_GAIN)
_CAPITAL_GAIN_SOURCES = ("brokerage_sale", "bond_fund_sale")
_BROKERAGE_DIVIDEND_SOURCES = (
    "dividend",
    "foreign_dividend",
    "eligible_canadian_dividend",
    "noneligible_canadian_dividend",
)


def cash_reserve_for_owner(owner) -> Decimal:
    """Return cash the Ontario taxpayer needs to keep for outstanding and projected tax."""
    policy = owner.model.tax_policy_for(owner)
    if not isinstance(policy, OntarioRetirementPolicy) or policy.owner is not owner:
        raise ValueError("Reserving Ontario tax requires the owner's Ontario return policy")
    return policy.cash_reserve_for_tax()


@dataclass(frozen=True)
class OntarioTaxInputs:
    income: Decimal
    age: int
    eligible_pension: Decimal
    option_deduction: Decimal
    salary: Decimal
    base_cpp: Decimal
    ei: Decimal
    repayable_ei: Decimal
    rate_year: int
    noneligible_dividends: Decimal = _ZERO
    eligible_dividends: Decimal = _ZERO
    cpp_retirement: Decimal = _ZERO
    oas_benefits: Decimal = _ZERO
    oas_threshold: Decimal | None = None
    projected_rates: OntarioRates | None = None
    donations: Decimal = _ZERO
    net_capital_gain: Decimal = _ZERO
    amt_carryforward_available: Decimal = _ZERO
    booked_interest: Decimal = _ZERO
    automatic_rrif_minimums: Decimal = _ZERO
    final_net_capital_loss: Decimal = _ZERO
    death_year: bool = False
    supported_spouse_income: Decimal | None = None

    def calculate(self, rrsp_deduction: Decimal) -> OntarioTax:
        return income_tax(
            self.income,
            self.age,
            year=self.rate_year,
            eligible_pension=self.eligible_pension,
            taxable_income_deduction=self.option_deduction,
            salary=self.salary,
            base_cpp=self.base_cpp,
            ei=self.ei,
            rrsp_deduction=rrsp_deduction,
            repayable_ei=self.repayable_ei,
            noneligible_dividends=self.noneligible_dividends,
            eligible_dividends=self.eligible_dividends,
            cpp_retirement=self.cpp_retirement,
            oas_benefits=self.oas_benefits,
            oas_threshold=self.oas_threshold,
            projected_rates=self.projected_rates,
            donations=self.donations,
            net_capital_gain=self.net_capital_gain,
            amt_carryforward_available=self.amt_carryforward_available,
            final_net_capital_loss=self.final_net_capital_loss,
            death_year=self.death_year,
            supported_spouse_income=self.supported_spouse_income,
        )


@dataclass
class OntarioReturn:
    tax_year: int
    owner: str
    settlement: date
    tax: OntarioTax
    withheld: Decimal
    working_income: dict[str, Decimal]
    tax_inputs: OntarioTaxInputs
    amount_settled: Decimal = _ZERO

    @property
    def balance(self) -> Decimal:
        return self.tax.total - self.withheld - self.working_income.get("cpp_overpayment", D(0))

    def to_record(self) -> dict:
        amounts = asdict(self.tax)
        for optional in (
            "ei_repayment",
            "oas_recovery",
            "federal_amt",
            "ontario_amt",
            "federal_amt_recovery",
            "ontario_amt_recovery",
        ):
            if not amounts[optional]:
                amounts.pop(optional)
        return {
            "year": self.tax_year,
            "owner": self.owner,
            "settlement": self.settlement.isoformat(),
            **{key: str(value) for key, value in amounts.items()},
            "total": str(self.tax.total),
            "withheld": str(self.withheld),
            "balance": str(self.balance),
            "outstanding": str(self.balance - self.amount_settled),
            **{key: str(value) for key, value in self.working_income.items()},
        }


@dataclass
class OntarioOpeningTax:
    tax_year: int
    settlement: date
    balance: Decimal
    amount_settled: Decimal = _ZERO
    estate: str | None = None
    return_type: str = "T1"
    t3_assessment: dict | None = None
    optional_assessment: dict | None = None
    filing_deadline: date | None = None
    estate_id: str | None = None

    def to_record(self) -> dict:
        return {
            "year": self.tax_year,
            **(self.t3_assessment or {}),
            **({"filing_deadline": self.filing_deadline.isoformat()} if self.filing_deadline else {}),
            **({"optional_assessment": self.optional_assessment} if self.optional_assessment else {}),
            **({"return_type": self.return_type} if self.return_type != "T1" else {}),
            **({"estate": self.estate} if self.estate is not None else {}),
            **({"estate_id": self.estate_id} if self.estate_id is not None else {}),
            "settlement": self.settlement.isoformat(),
            "balance": str(money(self.balance)),
            "amount_settled": str(money(self.amount_settled)),
            "outstanding": str(money(self.balance - self.amount_settled)),
        }


class OntarioRetirementPolicy:
    ACTIVITY_BOOKS = (
        "employment", "statements", "exercises", "dispositions", "dividends",
        "rentals", "rental_sales", "property_sales", "pensions", "donations",
    )

    @staticmethod
    def _reported_statement(values):
        for key, cls in (("employment", EmploymentIncome), ("ei_benefits", EIBenefits), ("option", OptionIncome)):
            if values.get(key) is not None:
                values[key] = cls(**values[key])
        return OntarioTaxStatement(**values)

    def year_to_date(self, year: int) -> dict:
        def wire(name, value):
            if name == "exercises":
                return asdict(value[0]), *value[1:]
            if name in ("employment", "statements", "dispositions"):
                return asdict(value)
            return value

        return {
            **{
                name: {key: wire(name, value) for (tax_year, key), value in getattr(self, name).items() if tax_year == year}
                for name in self.ACTIVITY_BOOKS
            },
            "income_entries": [
                {**asdict(entry), "income_type": entry.income_type.value} for entry in self.owner.income.entries
            ],
            "rrsp_deduction": self.rrsp_deductions.get(year, _ZERO),
            "tax_withheld": payments_of(self.owner, year).withheld_total,
            "rrif_tax_withheld": payments_of(self.owner, year).federal_by_employer.get("RRIF", 0.0),
        }

    def __init__(
        self,
        model,
        owner,
        settlement_dates: dict[int, date],
        *,
        freeze_2026: bool = False,
        freeze_after: int | None = None,
        schedule=None,
        oas_recovery_thresholds: dict[int, Decimal] | None = None,
        opening_balances: dict[int, tuple[Decimal, date]] | None = None,
        opening_activity=None,
        inherited_tax_balances=(),
        estate_certificate=None,
        optional_t1_assessments=(),
        death_properties=None,
        estate_t3_periods=(),
        pending_estate_t3=(),
        opening_fx_realized: Decimal = Decimal(0),
        opening_spousal_rrsp=None,
        spouse_credit_years=(),
        eligible_rrif_withholding=None,
        rrif_split_fraction: Decimal = Decimal(0),
        death_year_rrif_elections=None,
        final_loss_prior_deductions=None,
        booked_pension_splits=None,
        survivor_rrif_slips=None,
        spouse_rollover_at_death: bool = False,
        opening_allocation_marginal_rate: float | None = None,
        opening_amt_carryforwards: dict[int, Decimal] | None = None,
        indexation: tuple[int, Decimal] | None = None,
        payroll_indexation_pct: Decimal | None = None,
        estimate_registered_withholding: bool = False,
        track_foreign_cash_gains: bool = False,
    ):
        self.owner = owner
        self.settlement_dates = dict(settlement_dates)
        self.spouse_credit_years = frozenset(spouse_credit_years)
        self.eligible_rrif_withholding = dict(eligible_rrif_withholding or {})
        self.spousal_activity = SpousalRRSPBook(model.start_year, opening_spousal_rrsp)
        self.final_spouse = None
        self.rrif_split_fraction = rrif_split_fraction
        self.final_loss_prior_deductions = final_loss_prior_deductions
        self.death_year_rrif_elections = dict(death_year_rrif_elections or {})
        self.booked_pension_splits = dict(booked_pension_splits or {})
        self.survivor_rrif_slips = dict(survivor_rrif_slips or {})
        self.spouse_rollover_at_death = spouse_rollover_at_death
        self.estate_payer = None
        self.estate_certificate = estate_certificate
        self.optional_t1_assessments = optional_t1_assessments
        self.death_properties = death_properties or {}
        self.estate_t3_periods = estate_t3_periods
        self.pending_estate_t3 = []
        self.death_capital_gain: dict[int, Decimal] = {}
        self.death_period: tuple[int, int] | None = None
        self.oas_recovery_thresholds = dict(oas_recovery_thresholds or {})
        self.returns: dict[int, OntarioReturn] = {}
        self.opening_allocation_marginal_rate = opening_allocation_marginal_rate
        self.opening_balances = {
            year: OntarioOpeningTax(year, due, balance)
            for year, (balance, due) in sorted((opening_balances or {}).items())
        }
        self.inherited_tax_balances = [
            OntarioOpeningTax(entry.tax_year, entry.settles_on, entry.balance, estate=entry.estate, return_type=entry.return_type,
                              t3_assessment=entry.t3_assessment.model_dump(mode="json") if entry.t3_assessment else None,
                              optional_assessment=entry.optional_assessment.model_dump(mode="json") if entry.optional_assessment else None,
                              filing_deadline=entry.filing_deadline, estate_id=entry.estate_id)
            for entry in inherited_tax_balances
        ]
        self.opening_amt_carryforwards: dict[int, Decimal] = {}
        for origin_year, amount in sorted((opening_amt_carryforwards or {}).items()):
            val = money(D(str(amount)))
            if (
                origin_year >= model.start_year
                or origin_year < model.start_year - AMT_CARRYFORWARD_YEARS
                or val <= _ZERO
            ):
                raise ValueError("Opening AMT carryforwards must be positive amounts from the prior 7 tax years")
            self.opening_amt_carryforwards[origin_year] = val
        self.rrsp_deductions: dict[int, Decimal] = {}
        self.employment: dict[tuple[int, str], EmploymentIncome] = {}
        self.statements: dict[tuple[int, str], OntarioTaxStatement] = {}
        self.exercises: dict[tuple[int, str], tuple[OptionExercise, Decimal, Decimal]] = {}
        self.dispositions: dict[tuple[int, str], ShareDisposition] = {}
        self.dividends: dict[tuple[int, str], Decimal] = {}
        self.rentals: dict[tuple[int, str], tuple[Decimal, Decimal, Decimal]] = {}
        self.rental_sales: dict[tuple[int, str], Decimal] = {}
        self.property_sales: dict[tuple[int, str], Decimal] = {}
        self.pensions: dict[tuple[int, str], tuple[str, Decimal, Decimal]] = {}
        self.donations: dict[tuple[int, str], Decimal] = {}
        if freeze_2026 and freeze_after is not None:
            raise ValueError("Use either freeze_2026 or freeze_after")
        if indexation is not None and (freeze_2026 or freeze_after is not None):
            raise ValueError("Use either a rate freeze or a tax indexation assumption")
        if payroll_indexation_pct is not None:
            if indexation is None:
                raise ValueError("Payroll ceiling indexation requires tax indexation with a base year")
            payroll_indexation_pct = Decimal(str(payroll_indexation_pct))
            if not 0 <= payroll_indexation_pct <= 100:
                raise ValueError("Invalid Ontario payroll indexation rate")
        self.indexation = indexation
        self.payroll_indexation_pct = payroll_indexation_pct
        self.estimate_registered_withholding = estimate_registered_withholding
        self.foreign_cash_pool = None
        if track_foreign_cash_gains:
            from ..account.foreign_cash import ForeignCash

            accounts = [item for item in owner.accounts if isinstance(item, ForeignCash)]
            if any(account.units and account.opening_cad_basis is None for account in accounts):
                raise ValueError("USD cash tax tracking requires a CAD cost basis for each positive opening balance")
            self.foreign_cash_pool = ForeignCashTaxPool(
                sum((account.units for account in accounts), D(0)),
                sum((account.opening_cad_basis or D(0) for account in accounts), D(0)),
            )
        self.freeze_after = indexation[0] if indexation is not None else (2026 if freeze_2026 else freeze_after)
        if self.freeze_after is not None:
            ontario_rates(self.freeze_after)
        for year in range(model.start_year, model.end_year + 1):
            ontario_rates(self.rate_year(year))
        if owner.children or owner.qualifying_relatives:
            raise ValueError("Ontario retirement tax requires residents without dependants")
        for year in range(model.start_year, model.end_year + 1):
            if year not in self.settlement_dates or self.settlement_dates[year].year != year + 1:
                raise ValueError(f"Provide a following-year tax cash settlement date for {year}")
        opening = date(model.start_year, model.start_month, 1)
        if opening_activity is not None:
            from .income import IncomeEntry
            from .payments import payments_for

            replacements = {
                "employment": lambda value: EmploymentIncome(**value.model_dump()),
                "statements": lambda value: self._reported_statement(value.model_dump()),
                "exercises": lambda value: (OptionExercise(**value[0].model_dump()), *value[1:]),
                "dispositions": lambda value: ShareDisposition(**value.model_dump()),
            }
            for name in self.ACTIVITY_BOOKS:
                convert = replacements.get(name)
                getattr(self, name).update(
                    ((opening.year, key), convert(value) if convert is not None else value)
                    for key, value in getattr(opening_activity, name).items()
                )
            for value in opening_activity.income_entries:
                entry = value.model_dump()
                entry["income_type"] = IncomeType(entry["income_type"])
                owner.income.entries.append(IncomeEntry(**entry))
            if opening_activity.rrsp_deduction:
                self.rrsp_deductions[opening.year] = opening_activity.rrsp_deduction
            if opening_activity.tax_withheld:
                payments = payments_for(owner, opening.year)
                payments.add_withholding("RRIF", federal=opening_activity.rrif_tax_withheld)
                payments.add_withholding(
                    "opening tax", federal=opening_activity.tax_withheld - opening_activity.rrif_tax_withheld
                )
        if opening_fx_realized:
            if self.foreign_cash_pool is None:
                raise ValueError("Opening FX gain or loss requires foreign cash tax tracking")
            self.foreign_cash_pool.realized[opening.year] = opening_fx_realized
        if any(
            year >= model.start_year or entry.settlement < opening or money(entry.balance) != entry.balance
            for year, entry in self.opening_balances.items()
        ):
            raise ValueError("Opening tax must be a prior-year amount in cents with a future settlement")
        if any(entry.tax_year > model.start_year or entry.settlement < opening for entry in self.inherited_tax_balances):
            raise ValueError("Opening estate tax must have a past tax year and a future settlement")
        balances = [*self.opening_balances.values(), *self.inherited_tax_balances]
        owner.taxes_owed += float(sum(max(_ZERO, e.balance) for e in balances))
        owner.tax_refund_due += float(sum(max(_ZERO, -e.balance) for e in balances))
        if owner in model.ontario_taxpayers:
            raise ValueError("Configure one Ontario return policy per taxpayer")
        model.ontario_taxpayers[owner] = self
        if len(model.ontario_taxpayers) == 1:
            model.income_tax_policy = self
        if schedule is None:
            schedule = LifeEvents(model)
        self.schedule = schedule
        for pending in pending_estate_t3:
            if pending.period.year_end < opening:
                raise ValueError("A pending estate T3 must end on or after the model opening")
            schedule_t3(self, pending)
        for entry in self.opening_balances.values():
            when = entry.settlement
            if when.year <= model.end_year:
                schedule.add(
                    LifeEvent(
                        when.year,
                        f"Opening Ontario tax settlement for {entry.tax_year}",
                        self.settle,
                        entry.tax_year,
                        when,
                        month=when.month,
                        day=when.day,
                    )
                )
        for entry in self.inherited_tax_balances:
            when = entry.settlement
            if when.year <= model.end_year:
                schedule.add(LifeEvent(
                    when.year, f"Ontario tax settlement for estate of {entry.estate}", self.settle_balance, entry,
                    month=when.month, day=when.day,
                ))
        for year in range(model.start_year, model.end_year):
            when = self.settlement_dates[year]
            schedule.add(
                LifeEvent(
                    when.year, f"Ontario tax settlement for {year}", self.settle, year, when, month=when.month, day=when.day
                )
            )

    def tax_settlements(self):
        """All outstanding and settled return balances, including those imported at opening."""
        yield from self.opening_balances.values()
        yield from self.returns.values()
        yield from self.inherited_tax_balances

    def tax_obligations_for_owner(self):
        yield from self.tax_settlements()
        for policy in self.owner.model.ontario_taxpayers.values():
            if policy.estate_payer is self.owner:
                yield from policy.tax_settlements()

    def rate_year(self, year: int) -> int:
        return year if self.freeze_after is None else min(year, self.freeze_after)

    def payroll_rate_year(self, year: int) -> int:
        if self.indexation is not None and self.payroll_indexation_pct is not None and year > self.indexation[0]:
            return year
        return self.rate_year(year)

    def income_tax_rates(self, year: int) -> OntarioRates:
        if self.indexation is not None and year > self.indexation[0]:
            base_year, annual_pct = self.indexation
            return project_ontario_income_tax_rates(
                base_year, year, annual_pct, payroll_annual_pct=self.payroll_indexation_pct
            )
        return ontario_rates(self.rate_year(year))

    def payroll_rates(self, year: int) -> OntarioRates:
        return self.income_tax_rates(year)

    def home_sale_exclusion(self, owner, gain: float, principal_residence: bool) -> float:
        """Accept a supplied full principal residence designation for a simplified projection."""
        if owner is not self.owner or not principal_residence:
            raise ValueError("Ontario home sales require an explicit fully exempt principal residence designation")
        return max(0.0, gain)

    def validate_event(self, when: date, event_id: str) -> tuple[int, str]:
        model = self.owner.model
        if (when.year, when.month) != (model.year, model.month):
            raise ValueError("A tax event must be recorded in its effective month")
        key = when.year, event_id
        if any(
            key in records
            for records in (
                self.employment,
                self.exercises,
                self.dispositions,
                self.statements,
                self.dividends,
                self.pensions,
                self.rentals,
                self.rental_sales,
                self.property_sales,
                self.donations,
            )
        ):
            raise ValueError(f"Duplicate Ontario tax event: {event_id}")
        return key

    def record_employment(self, when: date, event_id: str, facts: EmploymentIncome) -> None:
        self.employment[self.validate_event(when, event_id)] = facts

    def record_statement(self, when: date, event_id: str, statement: OntarioTaxStatement) -> None:
        self.statements[self.validate_event(when, event_id)] = statement

    def validate_payroll(self, recipient, when: date, event_id: str, *, pay=None) -> None:
        if recipient is not self.owner:
            raise ValueError("This payroll connection requires its Ontario taxpayer")
        if pay is not None and pay.rate_year != self.payroll_rate_year(when.year):
            raise ValueError("Payroll rates must match the Ontario return rate year")
        self.validate_event(when, event_id)

    def record_payroll(self, pay, when: date, event_id: str) -> None:
        self.record_employment(when, event_id, EmploymentIncome.from_ontario_pay(pay))

    def record_option_exercise(
        self,
        when: date,
        event_id: str,
        exercise: OptionExercise,
        *,
        withheld: Decimal,
        payroll_withheld: Decimal = _ZERO,
    ) -> None:
        if withheld < 0 or payroll_withheld < 0:
            raise ValueError("Option tax and payroll withholding cannot be negative")
        self.exercises[self.validate_event(when, event_id)] = exercise, withheld, payroll_withheld

    def record_share_disposition(self, when: date, event_id: str, sale: ShareDisposition) -> None:
        self.dispositions[self.validate_event(when, event_id)] = sale

    def record_dividend(self, when: date, event_id: str, amount: Decimal) -> None:
        if amount <= 0:
            raise ValueError("Cash dividend must be positive")
        self.dividends[self.validate_event(when, event_id)] = amount

    def record_rental_income(self, when: date, event_id: str, rent: Decimal, costs: Decimal, interest: Decimal) -> None:
        self.rentals[self.validate_event(when, event_id)] = rent, costs, interest

    def record_rental_interest(self, when: date, event_id: str, interest: Decimal) -> None:
        if interest < 0:
            raise ValueError("Eligible rental interest cannot be negative")
        if interest:
            self.record_rental_income(when, event_id, _ZERO, _ZERO, money(interest))

    def record_rental_sale(self, when: date, event_id: str, gain: float) -> None:
        self.rental_sales[self.validate_event(when, event_id)] = money(Decimal(str(gain)))

    def record_personal_use_property_sale(self, when: date, event_id: str, gain: float) -> None:
        """Record a taxable Canadian personal-use property gain; losses are nil under ITA s. 40(2)(g)(iii)."""
        self.property_sales[self.validate_event(when, event_id)] = money(max(_ZERO, Decimal(str(gain))))

    def record_pension(self, when: date, event_id: str, kind: str, gross: Decimal, withheld: Decimal) -> None:
        if kind not in ("cpp", "oas") or not 0 <= withheld <= gross:
            raise ValueError("Invalid CPP or OAS gross payment or withholding")
        self.pensions[self.validate_event(when, event_id)] = kind, gross, withheld

    def record_donation(self, when: date, event_id: str, amount: Decimal) -> None:
        if amount <= 0:
            raise ValueError("A charitable gift must be positive")
        self.donations[self.validate_event(when, event_id)] = amount

    def prepare_rrsp_deduction(self, when: date, year: int, amount: Decimal, room) -> tuple[Decimal, OntarioTax | None]:
        check_deduction_date(when, year)
        if year not in self.settlement_dates:
            raise ValueError("The RRSP deduction year must be included in the Ontario tax projection")
        if when >= self.settlement_dates[year]:
            raise ValueError("The prior return must still be awaiting settlement when the contribution is made")
        total = money(self.rrsp_deductions.get(year, D(0)) + amount)
        limit = room.deduction_limit_for(year, self)
        if limit is None or total > limit:
            raise ValueError(f"The RRSP deduction exceeds the supplied limit for {year}")
        if year == when.year:
            return total, None
        if year not in self.returns:
            raise ValueError("The prior-year Ontario return must be available to revise")
        return total, self.returns[year].tax_inputs.calculate(total)

    def record_rrsp_deduction(self, year: int, total: Decimal, revised_tax: OntarioTax | None) -> None:
        self.rrsp_deductions[year] = total
        if revised_tax is not None:
            result = self.returns[year]
            before = result.balance
            result.tax = revised_tax
            result.working_income["rrsp_deduction"] = total
            self._post_balance_change(before, result.balance, f"{year} Canadian income tax revised for RRSP deduction")
            other = self.owner.model.ontario_taxpayers.get(self.owner.spouse)
            if other is not None and year in other.spouse_credit_years:
                spouse_return = other.returns[year]
                before = spouse_return.balance
                spouse_return.tax_inputs = replace(spouse_return.tax_inputs, supported_spouse_income=revised_tax.income)
                spouse_return.tax = spouse_return.tax_inputs.calculate(other.rrsp_deductions.get(year, _ZERO))
                other._post_balance_change(before, spouse_return.balance, f"{year} spouse credit revised")

    def working_income(self, year: int) -> dict[str, Decimal]:
        employment = [item for (y, _), item in self.employment.items() if y == year]
        exercises = [item for (y, _), item in self.exercises.items() if y == year]
        sales = [item for (y, _), item in self.dispositions.items() if y == year]
        statements = [item for (y, _), item in self.statements.items() if y == year]
        employment.extend(item.employment for item in statements if item.employment is not None)
        additional_options = [item.option for item in statements if item.option is not None]
        benefits = [item.ei_benefits for item in statements if item.ei_benefits is not None]
        gains = sum((sale.gain for sale in sales), D(0))
        gains += sum((gain for (y, _), gain in self.rental_sales.items() if y == year), D(0))
        gains += sum((gain for (y, _), gain in self.property_sales.items() if y == year), D(0))
        gains += self.death_capital_gain.get(year, D(0))
        if year == self.owner.model.year:
            gains += self.brokerage_gains()
        fx_pool = self.foreign_cash_pool
        if fx_pool is not None:
            gains += fx_pool.reportable(year)
        salary = sum((item.salary for item in employment), D(0))
        emp_base_cpp = sum((item.base_cpp for item in employment), D(0))
        emp_enhanced_cpp = sum((item.enhanced_cpp for item in employment), D(0))
        ei = sum((item.ei for item in employment), D(0))
        option_benefit = sum((item.benefit for item, _, _ in exercises), D(0)) + sum(
            (item.benefit for item in additional_options), D(0)
        )
        option_deduction = sum((item.deduction for item, _, _ in exercises), D(0)) + sum(
            (item.deduction for item in additional_options), D(0)
        )
        option_cpp = sum((payroll for _, _, payroll in exercises), D(0))
        rates = self.payroll_rates(year)
        enhanced_max = rates.cpp_max - rates.base_cpp_max + rates.cpp2_max
        if emp_base_cpp > rates.base_cpp_max or emp_enhanced_cpp > enhanced_max or ei > rates.ei_max:
            raise ValueError("Supply reconciled CPP and EI amounts after any overpayment calculation")
        reconciled_overpayment = _ZERO
        if option_cpp:
            pensionable = salary + option_benefit
            req_cpp1 = min(rates.cpp_max, money(max(_ZERO, pensionable - CPP_EXEMPTION) * rates.cpp_rate))
            cpp2_earnings = max(_ZERO, min(D(rates.yampe), pensionable) - D(rates.ympe))
            req_cpp2 = min(rates.cpp2_max, money(cpp2_earnings * rates.cpp2_rate))
            req_total = req_cpp1 + req_cpp2
            total_paid = emp_base_cpp + emp_enhanced_cpp + option_cpp
            allowable = min(total_paid, req_total)
            allowable_cpp1 = min(allowable, req_cpp1)
            base_cpp = min(rates.base_cpp_max, money(allowable_cpp1 * rates.cpp_base_rate / rates.cpp_rate))
            enhanced_cpp = allowable - base_cpp
            reconciled_overpayment = max(_ZERO, total_paid - req_total)
        else:
            base_cpp = emp_base_cpp
            enhanced_cpp = emp_enhanced_cpp
        facts = {
            "salary": salary,
            "base_cpp": base_cpp,
            "enhanced_cpp": enhanced_cpp,
            "ei": ei,
            "option_benefit": option_benefit,
            "option_deduction": option_deduction,
            "net_capital_gain": gains,
            "included_capital_gain": money(max(D(0), gains) * D(".5")),
            "share_basis_disposed": sum((sale.basis_disposed for sale in sales), D(0)),
        }
        if self.death_period and self.death_period[0] == year and gains < 0 and self.final_loss_prior_deductions is not None:
            facts["final_net_capital_loss_available"] = max(
                _ZERO, money(-gains / 2) - self.final_loss_prior_deductions,
            )
        if option_cpp:
            facts["option_cpp_withheld"] = option_cpp
        if fx_pool is not None:
            facts.update(usd_fx_realized=fx_pool.realized.get(year, D(0)), usd_fx_reportable=fx_pool.reportable(year))
        rental = [facts for (y, _), facts in self.rentals.items() if y == year]
        if rental:
            gross, costs, interest = (sum(amounts, D(0)) for amounts in zip(*rental, strict=True))
            facts.update(
                rental_gross=gross,
                rental_operating_cost=costs,
                rental_eligible_interest=interest,
                rental_net_income=gross - costs - interest,
            )
        statement_overpayment = sum((item.cpp_overpayment for item in statements), D(0))
        total_overpayment = statement_overpayment + reconciled_overpayment
        if statements:
            facts.update(
                {
                    "reported_interest": sum((item.taxable_interest for item in statements), D(0)),
                    "ei_benefits": sum((item.taxable for item in benefits), D(0)),
                    "repayable_regular_ei": sum((item.repayable_regular for item in benefits), D(0)),
                    "cpp_overpayment": total_overpayment,
                }
            )
        elif total_overpayment:
            facts["cpp_overpayment"] = total_overpayment
        pensions = [payment for (y, _), payment in self.pensions.items() if y == year]
        cpp = sum((gross for kind, gross, _ in pensions if kind == "cpp"), D(0)) + sum(
            (statement.cpp_retirement for statement in statements), D(0)
        )
        oas = sum((gross for kind, gross, _ in pensions if kind == "oas"), D(0)) + sum(
            (statement.oas_benefits for statement in statements), D(0)
        )
        pension_withheld = sum((withheld for _, _, withheld in pensions), D(0)) + sum(
            (statement.pension_withheld for statement in statements), D(0)
        )
        if cpp or oas:
            facts.update(cpp_retirement=cpp, oas_benefits=oas, pension_withheld=pension_withheld)
        dividends = sum((amount for (y, _), amount in self.dividends.items() if y == year), D(0))
        dividends += sum((statement.noneligible_dividends for statement in statements), D(0))
        eligible_divs, brok_noneligible_divs, foreign_divs = (
            self.brokerage_dividends() if year == self.owner.model.year else (_ZERO, _ZERO, _ZERO)
        )
        dividends += brok_noneligible_divs
        if dividends:
            facts.update(
                noneligible_dividends=dividends,
                taxable_noneligible_dividends=taxable_noneligible_dividends(dividends, self.rate_year(year)),
            )
        if eligible_divs:
            facts.update(
                eligible_dividends=eligible_divs,
                taxable_eligible_dividends=taxable_eligible_dividends(eligible_divs, self.rate_year(year)),
            )
        if foreign_divs:
            facts["foreign_dividends"] = foreign_divs
        if self.rrsp_deductions.get(year):
            facts["rrsp_deduction"] = self.rrsp_deductions[year]
        donations = sum((amount for (y, _), amount in self.donations.items() if y == year), D(0))
        if donations:
            facts["donations"] = donations
        return facts

    def brokerage_gains(self) -> Decimal:
        """Net brokerage and bond-fund capital gain recorded so far this year."""
        return money(
            sum(
                (
                    D(str(entry.amount))
                    for entry in self.owner.income.entries
                    if entry.income_type in _CAPITAL_GAIN_TYPES and entry.source in _CAPITAL_GAIN_SOURCES
                ),
                D(0),
            )
        )

    def brokerage_dividends(self) -> tuple[Decimal, Decimal, Decimal]:
        """Current-year brokerage cash dividends partitioned as (eligible, non-eligible, foreign)."""
        eligible = _ZERO
        noneligible = _ZERO
        foreign = _ZERO
        for entry in self.owner.income.entries:
            if not entry.amount or entry.income_type != IncomeType.QUALIFIED_DIVIDEND:
                continue
            source = entry.source or ""
            amount = D(str(entry.amount))
            if source == "eligible_canadian_dividend":
                eligible += amount
            elif source == "noneligible_canadian_dividend":
                noneligible += amount
            elif source in ("dividend", "foreign_dividend"):
                foreign += amount
        return money(eligible), money(noneligible), money(foreign)

    def amt_carryforwards_before(self, year: int) -> dict[int, Decimal]:
        """Remaining unexpired federal AMT carryforwards by origin year available for ``year``."""
        remaining = {origin: amount for origin, amount in self.opening_amt_carryforwards.items() if origin < year}
        for settled_year, ret in sorted(self.returns.items()):
            if settled_year >= year:
                break
            if ret.tax.federal_amt > _ZERO:
                remaining[settled_year] = ret.tax.federal_amt
            recovered = ret.tax.federal_amt_recovery
            if recovered > _ZERO:
                for origin in sorted(remaining):
                    if settled_year - AMT_CARRYFORWARD_YEARS <= origin < settled_year and recovered > _ZERO:
                        used = min(remaining[origin], recovered)
                        remaining[origin] -= used
                        recovered -= used
                        if remaining[origin] <= _ZERO:
                            del remaining[origin]
        return {
            origin: amount
            for origin, amount in remaining.items()
            if year - AMT_CARRYFORWARD_YEARS <= origin < year and amount > _ZERO
        }

    def available_amt_carryforward(self, year: int) -> Decimal:
        """Total unexpired prior-7-year federal AMT carryforward available in ``year``."""
        return sum(self.amt_carryforwards_before(year).values(), _ZERO)

    def taxable_income_to_date(self) -> Decimal:
        """Taxable income on the owner's current-year return from the income recorded so far."""
        from ..people.tax_unit import TaxUnit

        return self.calculate(TaxUnit.for_member(self.owner)).taxable_income

    def gross_for_taxable_income_target(
        self,
        target: Decimal,
        *,
        is_noneligible_dividend: bool = False,
        max_gross: Decimal | None = None,
        registered_account=None,
    ) -> Decimal:
        """Whole-cent gross withdrawal (or cash dividend) bringing current-year taxable income to ``target``.

        Accounts for OAS recovery clawback feedback on taxable income so sequential target draws
        across multiple accounts reach the exact target without over- or under-drawing.
        """
        from dataclasses import replace

        from ..people.tax_unit import TaxUnit

        unit = TaxUnit.for_member(self.owner)
        base_inputs = self._tax_inputs(unit)
        rrsp_ded = self.rrsp_deductions.get(self.owner.model.year, _ZERO)
        current = base_inputs.calculate(rrsp_ded).taxable_income
        if current >= target:
            return _ZERO

        def taxable_at(gross_cents: int) -> Decimal:
            gross = Decimal(gross_cents) / 100
            if registered_account is not None and registered_account.spousal_contributor is not None:
                trial = self._tax_inputs(unit, projected_draw=(registered_account, gross))
            elif is_noneligible_dividend:
                trial = replace(base_inputs, noneligible_dividends=base_inputs.noneligible_dividends + gross)
            else:
                trial = replace(base_inputs, income=base_inputs.income + gross)
            return trial.calculate(rrsp_ded).taxable_income

        gap = target - current
        # Even at maximum 15% OAS clawback, each $1 of ordinary income adds at least $0.85 to taxable income.
        multiple = self.taxable_dividend_multiple(self.owner.model.year) if is_noneligible_dividend else D(1)
        upper_amount = (gap / (D(".80") * multiple)) + D(2)
        hi = int((upper_amount * 100).to_integral_value(rounding="ROUND_CEILING"))
        if max_gross is not None:
            cap = int((max_gross * 100).to_integral_value(rounding="ROUND_DOWN"))
            # Attributed payments can leave the annuitant's taxable income flat across the entire pool.
            hi = cap if registered_account is not None and registered_account.spousal_contributor is not None else min(hi, cap)
        if hi <= 0:
            return _ZERO
        if taxable_at(hi) <= target:
            return Decimal(hi) / 100
        lo = 0
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if taxable_at(mid) <= target:
                lo = mid
            else:
                hi = mid
        return Decimal(lo) / 100

    def taxable_dividend_multiple(self, year: int) -> Decimal:
        """Grossed-up taxable amount per dollar of non-eligible dividend paid in the year."""
        return ontario_rates(self.rate_year(year)).noneligible_dividend_grossup

    def calculate(self, unit, additional_income=0, additional_preferential=0, additional_short_term=0) -> OntarioTax:
        inputs = self._tax_inputs(unit, additional_income, additional_preferential, additional_short_term)
        return inputs.calculate(self.rrsp_deductions.get(self.owner.model.year, D(0)))

    def _tax_inputs(
        self, unit, additional_income=0, additional_preferential=0, additional_short_term=0, *,
        facts=None, apply_split=True, projected_draw=None,
    ) -> OntarioTaxInputs:
        if unit.members != [self.owner] or additional_preferential or additional_short_term:
            raise ValueError("This Ontario policy requires one taxpayer and Canadian income facts")
        year = self.owner.model.year
        death_year = self.death_period is not None and year == self.death_period[0]
        age = self.owner.age if death_year else self.owner.age_in(year)
        gross = D(str(additional_income))
        eligible = booked_interest = automatic_rrif_minimums = D(0)
        for entry in self.owner.income.entries:
            if not entry.amount:
                continue
            source = entry.source or ""
            if entry.income_type in _CAPITAL_GAIN_TYPES and source in _CAPITAL_GAIN_SOURCES:
                # Included through working_income with the year's other capital gains and losses.
                continue
            if entry.income_type == IncomeType.QUALIFIED_DIVIDEND and source in _BROKERAGE_DIVIDEND_SOURCES:
                # Included through working_income as Canadian eligible, non-eligible, or foreign dividends.
                continue
            amount = D(str(entry.amount))
            if entry.income_type == IncomeType.PRETAX_DISTRIBUTION and source.startswith(("RRSP ", "RRIF ", "registered deemed disposition")):
                if source == "RRIF minimum":
                    automatic_rrif_minimums += amount
                if age >= 65 and source.startswith("RRIF "):
                    eligible += amount
            elif entry.income_type == IncomeType.INTEREST:
                booked_interest += amount
            elif entry.income_type != IncomeType.PENSION:
                raise ValueError(f"Unsupported Ontario income: {entry.income_type.value} ({source})")
            gross += amount
        if projected_draw and projected_draw[0].owner is self.owner:
            account, proposed = projected_draw
            gross += proposed
            if age >= 65 and account.kind == "RRIF":
                eligible += proposed
        if age >= 65:
            remaining = max(0.0, additional_income)
            for account in self.owner.canadian_deferred:
                proposed = min(remaining, account.balance)
                if account.kind == "RRIF":
                    eligible += D(str(proposed))
                remaining -= proposed
        facts = self.working_income(year) if facts is None else facts
        employment = facts["salary"] + facts["option_benefit"]
        gross += facts.get("reported_interest", D(0)) + facts.get("ei_benefits", D(0))
        gross += facts.get("rental_net_income", D(0)) + facts.get("foreign_dividends", D(0))
        other_net = gross + employment + facts["included_capital_gain"] - facts["enhanced_cpp"]
        inputs = OntarioTaxInputs(
            money(other_net),
            age,
            money(eligible),
            facts["option_deduction"],
            employment,
            facts["base_cpp"],
            facts["ei"],
            facts.get("repayable_regular_ei", D(0)),
            self.rate_year(year),
            noneligible_dividends=facts.get("noneligible_dividends", D(0)),
            eligible_dividends=facts.get("eligible_dividends", D(0)),
            cpp_retirement=facts.get("cpp_retirement", D(0)),
            oas_benefits=facts.get("oas_benefits", D(0)),
            oas_threshold=self.oas_recovery_thresholds.get(year),
            projected_rates=self.income_tax_rates(year),
            donations=facts.get("donations", D(0)),
            net_capital_gain=facts["net_capital_gain"],
            amt_carryforward_available=self.available_amt_carryforward(year),
            booked_interest=booked_interest,
            automatic_rrif_minimums=automatic_rrif_minimums,
            final_net_capital_loss=facts.get("final_net_capital_loss_available", _ZERO),
            death_year=death_year,
        )

        spouse = self.owner.spouse or self.final_spouse
        other = self.owner.model.ontario_taxpayers.get(spouse)
        rrsp, rrif = self._attributed(year, projected_draw) if not death_year else (_ZERO, _ZERO)
        outgoing = (_ZERO, _ZERO)
        if other is not None and not other.owner.is_deceased:
            outgoing = other._attributed(year, projected_draw)
        adjustment = rrsp + rrif - sum(outgoing)
        if adjustment or rrif or outgoing[1]:
            inputs = replace(
                inputs, income=inputs.income + adjustment,
                eligible_pension=inputs.eligible_pension + (rrif - outgoing[1] if age >= 65 else _ZERO),
            )
        if not apply_split:
            return inputs
        inputs = self._split_pension(inputs, projected_draw)
        if year in self.spouse_credit_years:
            from ..people.tax_unit import TaxUnit

            if other is None or death_year or other.owner.is_deceased or year in other.spouse_credit_years:
                raise ValueError("The ordinary spouse credit requires one claimant and two living Ontario spouses")
            other_inputs = other._tax_inputs(TaxUnit.for_member(spouse), projected_draw=projected_draw)
            net = other_inputs.calculate(other.rrsp_deductions.get(year, _ZERO)).income
            inputs = replace(inputs, supported_spouse_income=net)
        return inputs

    def _attributed(self, year, projected_draw):
        if projected_draw is None:
            return self.spousal_activity.attributed(year)
        account, gross = projected_draw
        if account.spousal_contributor is not self.owner or account.owner.spouse is not self.owner:
            return self.spousal_activity.attributed(year)
        if account.kind == "RRSP":
            return self.spousal_activity.attributed(year, additional_rrsp=gross)
        excess = max(_ZERO, gross - account.remaining_minimum(year))
        return self.spousal_activity.attributed(year, additional_rrif=excess)

    def _split_pension(self, inputs: OntarioTaxInputs, projected_draw=None) -> OntarioTaxInputs:
        from ..people.tax_unit import TaxUnit

        owner = self.owner
        booked = self.booked_pension_splits.get(owner.model.year)
        if booked is not None:
            amount, _ = booked
            eligible = max(_ZERO, inputs.eligible_pension + (amount if inputs.age >= 65 else _ZERO))
            return replace(inputs, income=inputs.income + amount, eligible_pension=eligible)
        spouse = owner.spouse
        policy = owner.model.ontario_taxpayers.get(spouse)
        if not self.rrif_split_fraction and (policy is None or not policy.rrif_split_fraction):
            return inputs
        if policy is None or spouse.is_deceased or owner.is_deceased:
            raise ValueError("RRIF pension splitting requires two living configured Ontario spouses")
        if self.rrif_split_fraction and policy.rrif_split_fraction:
            raise ValueError("Only one spouse may transfer pension income in a tax year")
        if self.rrif_split_fraction:
            amount = money(inputs.eligible_pension * self.rrif_split_fraction)
            return replace(inputs, income=inputs.income - amount, eligible_pension=inputs.eligible_pension - amount)
        other = policy._tax_inputs(TaxUnit.for_member(spouse), apply_split=False, projected_draw=projected_draw)
        amount = money(other.eligible_pension * policy.rrif_split_fraction)
        eligible = inputs.eligible_pension + (amount if inputs.age >= 65 else D(0))
        return replace(inputs, income=inputs.income + amount, eligible_pension=eligible)

    def _book_death_year_split(self, year, month, survivor):
        from ..people.tax_unit import TaxUnit

        election = self.death_year_rrif_elections.get(year)
        if election:
            if survivor is None or election.married_months > month:
                raise ValueError("Death-year RRIF election requires eligible spouses and valid months through death")
            if election.donor == "deceased":
                # Death ends the donor's taxation year. Deemed plan proceeds are ineligible.
                eligible = self._tax_inputs(TaxUnit.for_member(self.owner), apply_split=False).eligible_pension
                if self.owner.age < 65:
                    eligible = _ZERO
                withheld = self.pension_split_withholding(year)
                months, sign = month, -1
            else:
                eligible, withheld = election.survivor_annual_eligible, election.survivor_annual_withheld
                if survivor.owner.age_in(year) < 65:
                    raise ValueError("A surviving ordinary RRIF donor must be at least 65")
                survivor.survivor_rrif_slips[year] = (eligible, withheld)
                months, sign = 12, 1
            amount = money(eligible * election.fraction * election.married_months / months)
            transfer = money(withheld * amount / eligible) if eligible else _ZERO
            self.booked_pension_splits[year] = (sign * amount, sign * transfer)
            survivor.booked_pension_splits[year] = (-sign * amount, -sign * transfer)
        # A standing ordinary election ends with this marriage.
        self.rrif_split_fraction = _ZERO
        if survivor is not None:
            survivor.rrif_split_fraction = _ZERO

    def prepare_final_return(self, inheritor, spouse) -> None:
        """Book dispositions before transfer and assess after any death-month pension receipts."""
        from ..account.bank import BankAccount
        from ..account.brokerage import BrokerageAccount
        from ..account.canadian import CanadianRetirementAccount, CanadianTFSA
        from ..account.cash_reserve import CashReserve
        from ..spec.schema import PendingEstateT3
        owner = self.owner
        model = owner.model
        year, month = model.year, model.month
        self.final_spouse = spouse
        # T2205 excludes every withdrawal in the contributor's year of death.
        self.spousal_activity = SpousalRRSPBook(year)
        other_policy = model.ontario_taxpayers.get(spouse)
        self._book_death_year_split(year, month, other_policy)
        if inheritor not in model.ontario_taxpayers:
            raise ValueError("An Ontario final return requires a surviving Ontario estate payer")
        if owner.trusts or model.registries.annuities.get_items(owner) or owner.private_option_grants:
            raise ValueError("Trusts, annuities and employee options need separate death-date entitlements and tax treatment")
        on = date(year, month, 1)
        if self.estate_certificate and self.estate_certificate.application_date < on:
            raise ValueError("An estate certificate application cannot precede the death")
        validate_periods(self.estate_t3_periods, on)
        appraised = appraised_positions(owner, self.death_properties, spouse, on)
        accounts = [item for item in owner.accounts if item not in appraised]
        for account in accounts:
            if (
                not isinstance(account, (BankAccount, BrokerageAccount, CashReserve, CanadianRetirementAccount, CanadianTFSA))
                or getattr(account, "joint_owner", None) is not None
                or owner._designated_beneficiary(account) is not None
            ):
                raise ValueError("The Ontario final return requires individually owned, supported residual accounts")
        rollover = self.spouse_rollover_at_death and inheritor is spouse
        gain = sum((disposition_gain(facts) for facts in appraised.values()), D(0))
        if not rollover:
            gain += sum((D(str(a.balance - a.cost_basis)) for a in accounts if isinstance(a, BrokerageAccount)), D(0))
        if self.final_loss_prior_deductions is None and gain + self.working_income(year)["net_capital_gain"] < 0:
            raise ValueError("Use an external final return for death-year net capital loss relief")
        self.death_capital_gain[year] = money(gain)
        transfer_appraisals(appraised, on, inheritor)
        if rollover:
            self._prepare_registered_rollovers(inheritor, accounts)
        else:
            for account in accounts:
                if isinstance(account, CanadianRetirementAccount):
                    amount = account.withdraw(account.balance)
                    owner.income.add(IncomeType.PRETAX_DISTRIBUTION, amount, source="registered deemed disposition")
                    owner.receive_cash(amount, kind=FlowKind.INHERITANCE, from_account=account,
                                       cause="registered plan proceeds on death")
                    model.registries.canadian_deferred.unregister(owner, account)
                    account.remove()
                elif isinstance(account, CanadianTFSA):
                    amount = account.withdraw(account.balance)
                    owner.receive_cash(amount, kind=FlowKind.INHERITANCE, from_account=account, cause="TFSA value at death")
                    model.registries.tfsas.unregister(owner, account)
                    account.remove()
        if month <= 10:
            due = date(year + 1, 4, 30)
        else:
            # Mortality runs on the first of the month.
            due = date(year + 1, month - 6, 1)
        previous_due = self.settlement_dates[year]
        self.settlement_dates[year] = due
        self.estate_payer = inheritor
        if self.optional_t1_assessments:
            from .ontario_estate import accrue_optional_returns
            accrue_optional_returns(self, on, due)
        if self.estate_certificate:
            from .ontario_estate import accrue_estate_administration_tax
            accrue_estate_administration_tax(self, on, self.estate_certificate)
        for period in self.estate_t3_periods:
            schedule_t3(self, PendingEstateT3(death_on=on, estate=owner.name, estate_id=owner.spec_id, period=period))
        self.death_period = year, month
        for policy in model.ontario_taxpayers.values():
            if policy.estate_payer is owner:
                policy.estate_payer = inheritor
        self.schedule.add(LifeEvent(
            year, f"Accrue Ontario final return for {year}", self.assess_final_return,
            month=month, day=monthrange(year, month)[1], stage="post_step",
        ))
        if due != previous_due and due.year <= model.end_year:
            self.schedule.add(LifeEvent(
                due.year, f"Ontario final return settlement for {year}", self.settle, year, due, month=due.month, day=due.day,
            ))

    def assess_final_return(self) -> None:
        from ..people.tax_unit import TaxUnit

        result = self._draft_return(TaxUnit.for_member(self.owner))
        self.returns[result.tax_year] = result
        self._post_balance_change(D(0), result.balance, f"{result.tax_year} Ontario final return accrued")

    @staticmethod
    def _prepare_registered_rollovers(inheritor, accounts) -> None:
        from ..account.canadian import CanadianRetirementAccount, CanadianTFSA
        for account in accounts:
            if isinstance(account, CanadianRetirementAccount):
                account.spousal_contributor = None
                if account.kind == "RRSP" and inheritor.age_in(inheritor.model.year) > 71:
                    raise ValueError("A spouse past RRSP maturity needs an explicit eligible transfer destination")
                account.owner_birth = date(inheritor.birth_year, inheritor.birth_month, 1)
                if account.kind == "RRSP":
                    account.minimum_age_birth = account.owner_birth
                    account.room = next((a.room for a in inheritor.canadian_deferred if a.room is not None), None)
            elif isinstance(account, CanadianTFSA):
                room = next((a.room for a in inheritor.tfsas), None)
                if room is None:
                    raise ValueError("Configure the surviving TFSA successor's own contribution room")
                account.room = room

    def __call__(self, unit, **additional) -> TaxesDue:
        tax = self.calculate(unit, **additional)
        result = TaxesDue(
            federal=float(tax.federal + tax.ei_repayment + tax.oas_recovery),
            state=float(tax.ontario + tax.health_premium),
        )
        result.total_income = float(tax.income)
        result.taxable_income = result.taxable_ordinary = float(tax.taxable_income)
        result.ordinary_tax = result.federal
        return result

    def _draft_return(self, unit) -> OntarioReturn:
        owner = self.owner
        year = owner.model.year
        facts = self.working_income(year)
        inputs = self._tax_inputs(unit, facts=facts)
        tax = inputs.calculate(self.rrsp_deductions.get(year, D(0)))
        withheld = D(str(payments_of(owner, year).withheld_total))
        withheld += sum(item.withheld for (y, _), item in self.employment.items() if y == year)
        withheld += sum(amount for (y, _), (_, amount, _) in self.exercises.items() if y == year)
        withheld += sum(item.withheld for (y, _), item in self.statements.items() if y == year)
        withheld += sum(amount for (y, _), (_, _, amount) in self.pensions.items() if y == year)
        withheld += self.booked_pension_splits.get(year, (_ZERO, _ZERO))[1]
        other = owner.model.ontario_taxpayers.get(owner.spouse)
        if self.rrif_split_fraction and owner.age_in(year) >= 65:
            withheld -= self._split_withholding(year)
        if other is not None and other.rrif_split_fraction and other.owner.age_in(year) >= 65:
            withheld += other._split_withholding(year)
        return OntarioReturn(year, owner.name, self.settlement_dates[year], tax, money(withheld), facts, inputs)

    def _split_withholding(self, year: int) -> Decimal:
        return money(self.pension_split_withholding(year) * self.rrif_split_fraction)

    def pension_split_withholding(self, year):
        held = D(str(payments_of(self.owner, year).federal_by_employer.get("RRIF", 0.0)))
        other = self.owner.model.ontario_taxpayers.get(self.owner.spouse or self.final_spouse)
        if other is not None and held and other.spousal_activity.attributed(year)[1]:
            if year not in self.eligible_rrif_withholding:
                raise ValueError("RRIF attribution and splitting require eligible_rrif_withholding from T1032 line 35")
            eligible = self.eligible_rrif_withholding[year]
            if self.owner.model.month == 12 and eligible > held:
                raise ValueError("Eligible RRIF withholding exceeds the tax withheld on the annuitant's slips")
            return min(eligible, held)
        return held

    def allocation_draft_return(self) -> OntarioReturn:
        """Read the current draft return as of this month's bills."""
        from ..people.tax_unit import TaxUnit

        return self._draft_return(TaxUnit.for_member(self.owner))

    def settled_marginal_rate(self, year: int) -> float | None:
        settled = self.returns.get(year)
        if settled is None:
            return None
        deduction = self.rrsp_deductions.get(year, _ZERO)
        return self._incremental_rate(settled.tax_inputs, deduction, settled.tax)

    @staticmethod
    def _incremental_rate(inputs: OntarioTaxInputs, deduction: Decimal, base: OntarioTax) -> float:
        increment = D(100)
        with_interest = replace(inputs, income=inputs.income + increment)
        return float((with_interest.calculate(deduction).total - base.total) / increment)

    def needs_allocation_draft(self) -> bool:
        model = self.owner.model
        return (
            model.year == model.start_year
            and model.year not in self.returns
            and model.year - 1 not in self.returns
            and self.opening_allocation_marginal_rate is None
        )

    def projected_marginal_rate(self, *, draft: OntarioReturn | None = None) -> float:
        """Tax on the next $100 of ordinary income, as a fraction of the increment."""
        model = self.owner.model
        year = model.year
        prior = self.settled_marginal_rate(year - 1)
        if prior is not None:
            return prior
        if year != model.start_year:
            return 0.0
        if self.opening_allocation_marginal_rate is not None:
            return self.opening_allocation_marginal_rate
        if draft is None:
            draft = self.returns.get(year) or self.allocation_draft_return()
        inputs = draft.tax_inputs
        deduction = self.rrsp_deductions.get(year, _ZERO)
        statements = [item for (y, _), item in self.statements.items() if y == year]
        simulated_extra = D(12) / (model.month - model.start_month + 1) - 1
        calendar_extra = D(12) / model.month - 1
        facts = draft.working_income
        reported_interest = facts.get("reported_interest", _ZERO)
        salary_extra = facts["salary"] * (
            calendar_extra if any(item.employment is not None for item in statements) else simulated_extra
        )
        recurring_extra = (
            salary_extra
            + facts.get("rental_net_income", _ZERO) * simulated_extra
            + (inputs.booked_interest + reported_interest) * (calendar_extra if reported_interest else simulated_extra)
        )
        # Automatic minima catch up to the calendar month even in a partial opening year.
        minimums_extra = inputs.automatic_rrif_minimums * (D(12) / model.month - 1)
        inputs = replace(
            inputs,
            income=inputs.income + recurring_extra + minimums_extra,
            eligible_pension=inputs.eligible_pension + (minimums_extra if inputs.age >= 65 else _ZERO),
            salary=inputs.salary + salary_extra,
            cpp_retirement=inputs.cpp_retirement
            * (1 + (calendar_extra if any(item.cpp_retirement for item in statements) else simulated_extra)),
            oas_benefits=inputs.oas_benefits
            * (1 + (calendar_extra if any(item.oas_benefits for item in statements) else simulated_extra)),
        )
        return self._incremental_rate(inputs, deduction, inputs.calculate(deduction))

    def forecast_funding_rates(self, year, ordinary_target, total_target, fallback):
        """Approximate draw taxes at the plan's registered-income and full-income thresholds."""
        from ..canada.pensions import CanadianPension
        from ..cash_funding import FundingRates

        rate_year = self.rate_year(year)
        age = self.owner.age_in(year)
        rates = self.income_tax_rates(year)
        multiple = self.taxable_dividend_multiple(year)
        increment = D(100)
        if total_target or ordinary_target:
            ordinary = max(_ZERO, ordinary_target)
            dividends = max(_ZERO, total_target - ordinary) / multiple
            oas = sum((
                pension.monthly_payment(date(year, month, 1), rate_year=rate_year)
                for pension in self.owner.benefits
                if isinstance(pension, CanadianPension) and pension.kind == "oas"
                for month in range(1, 13) if (year, month) >= pension.starts
            ), _ZERO)

            def total(income, dividend, gain=_ZERO):
                return income_tax(
                    income + gain / 2,
                    age,
                    year=rate_year,
                    projected_rates=rates,
                    noneligible_dividends=dividend,
                    net_capital_gain=gain,
                    oas_benefits=oas,
                    oas_threshold=self.oas_recovery_thresholds.get(year),
                ).total

            planned = float((total(ordinary + increment, _ZERO) - total(ordinary, _ZERO)) / increment)
            base = total(ordinary, dividends)
            now = float((total(ordinary + increment, dividends) - base) / increment)
            dividend = float((total(ordinary, dividends + increment) - base) / increment)
            planned_dividend = float((base - total(ordinary, _ZERO)) / dividends) if dividends else dividend
            gains = float((total(ordinary, dividends, increment) - base) / increment)
        else:
            now = planned = fallback
            # Subtract the noneligible credit from the ordinary marginal charge on grossed-up dividends.
            dividend = max(0.0, fallback * float(multiple) - 0.12)
            planned_dividend = dividend
            gains = now * 0.5
        return FundingRates(now, planned, gains, dividend, self.estimate_registered_withholding, planned_dividend)

    def cash_reserve_for_tax(self, *, draft: OntarioReturn | None = None) -> Decimal:
        """Payables to retain before making an optional principal payment from settled cash."""
        year = self.owner.model.year
        outstanding = money(D(str(self.owner.assessed_tax.balance)))
        if year not in self.returns:
            draft = self.allocation_draft_return() if draft is None else draft
            outstanding += max(_ZERO, draft.balance)
        return outstanding

    def settle_year(self, unit) -> None:
        owner = self.owner
        result = self._draft_return(unit)
        year = result.tax_year
        if year in self.survivor_rrif_slips:
            eligible = self._tax_inputs(unit, apply_split=False).eligible_pension
            withheld = money(D(str(payments_of(owner, year).federal_by_employer.get("RRIF", 0))))
            if (eligible, withheld) != self.survivor_rrif_slips[year]:
                raise ValueError("Surviving donor's annual RRIF slip inputs differ from booked eligible income or tax")
        self.returns[year] = result
        cause = f"{year} Canadian income tax" + (" refund accrued" if result.balance < 0 else " accrued")
        self._post_balance_change(D(0), result.balance, cause)
        owner.stat_taxable_income = float(result.tax.taxable_income)
        unit._record_stats(self(unit))

    def _post_balance_change(self, before: Decimal, after: Decimal, cause: str, *, authority: str = "CRA") -> None:
        from ..people.tax_unit import tax_due_label, tax_refund_label

        owner = self.estate_payer or self.owner
        due_change = float(max(D(0), after) - max(D(0), before))
        refund_change = float(max(D(0), -after) - max(D(0), -before))
        owner.taxes_owed += due_change
        owner.tax_refund_due += refund_change
        owner.model.ledger.post(due_change, FlowKind.TAX, from_account=tax_due_label(owner), sink=authority, cause=cause)
        owner.model.ledger.post(
            refund_change, FlowKind.TAX, to_account=tax_refund_label(owner), source=authority, cause=cause
        )

    def settle(self, year: int, scheduled_on: date | None = None) -> None:
        result = self.opening_balances.get(year) or self.returns.get(year)
        if result is not None and (scheduled_on is None or scheduled_on == result.settlement):
            self.settle_balance(result)

    def settle_balance(self, result) -> None:
        from ..people.tax_unit import TaxUnit, tax_due_label, tax_refund_label

        owner = self.estate_payer or self.owner
        year = result.tax_year
        estate = getattr(result, "estate", None) or (self.owner.name if self.estate_payer is not None else None)
        reference = f"{year} Canadian income tax" + (f" for estate of {estate}" if estate is not None else "")
        if getattr(result, "return_type", None) == "Ontario estate administration tax":
            reference = f"Ontario estate administration tax for {estate}"
        if getattr(result, "optional_assessment", None):
            reference = f"{year} {result.return_type} for {estate}"
        if getattr(result, "return_type", None) == "T3":
            reference = f"{year} estate T3 for {estate}"
        outstanding = result.balance - result.amount_settled
        if outstanding > 0:
            remaining = TaxUnit.for_member(owner).pay_bills(
                float(outstanding),
                kind=FlowKind.TAX,
                to_account=tax_due_label(owner),
                cause=f"{reference} payment",
                dividend_on=result.settlement,
            )
            paid = outstanding - money(D(str(remaining)))
            owner.taxes_owed -= float(paid)
            result.amount_settled += paid
        elif outstanding < 0:
            owner.receive_cash(
                float(-outstanding),
                kind=FlowKind.TAX,
                from_account=tax_refund_label(owner),
                cause=f"{reference} refund paid",
            )
            owner.tax_refund_due += float(outstanding)
            result.amount_settled += outstanding
