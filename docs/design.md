# Design principles

This page sets out how the engine's code should be structured. `AGENTS.md` describes how the code works today; this page says what shape changes must take. Read it before changing the engine's code or structure. Skip it when you're only running scenarios or the optimizer.

Plans for individual fixes don't belong here. Record each decision below with its date.

## Principles

1. **Everything is a collection of instances of a generic base type.** Properties, other assets, liabilities, accounts and people are each held as collections. Model each one as an instance of a base type, not as a named slot such as `old_home` or `new_home`. Two homes, or a third one later, are simply more entries in the collection.
2. **Common logic lives in the base type, and every common flow iterates the whole collection.** Servicing, prepayment, sale, payoff, value at the horizon, net worth, cash allocation and reporting work through the base interface. A flow must never pick out specific types.
3. **Edge cases are layered on top.** Put rules that only some instances need, such as CRA interest tracing, mortgage prepayment privileges or Ontario rental rules, in subclasses or strategy objects on top of the base type. Don't create a parallel one-off type, and don't add a per-scenario code path.
4. **Use configuration, not code, for new instances.** Adding another property, loan or account should take only a spec change. If it needs new code, the base type is missing something, so fix the base type.
5. **Use one rule per cash direction.** All surplus cash, from any source (salary, a home or share sale, a maturity), goes through one allocator. All shortfalls go through one withdrawal waterfall. Don't schedule surplus or prepayment logic in date windows tied to a scenario.
6. **This is a hard fork, purpose-built for one household planner.** Reshape the base classes whenever the principles need it, without regard to compatibility with upstream `sw23/life-model`. Cherry-pick upstream fixes only when one matters.

These principles exist because one-off types have repeatedly dropped out of the common flows and shown up as modelling artifacts, for example a debt type missing from the debt list or sale cash left idle in the bank.

## Base types

### `Asset`

`Person.assets` holds owned instances of `Asset`. Each exposes its current value and finds secured
liabilities through their collateral links. The balance sheet reads every asset's value. On sale, the
subclass applies its tax treatment and uses the base sale settlement to cover closing costs, clear
secured debts at their payoff amounts and bank the net proceeds. The owner funds an underwater
closing through the household waterfall. Banked proceeds go to the cash allocator. `Home` implements
the interface, including its own valuation and growth, and a home held at the horizon retains its value.

### `Liability`

A liability has a balance, an interest rate and an after-tax cost that reflects its deductible share. Its interface is `service_month()`, `prepay_capacity(when)`, `prepay(amount, when, payer=)` and `payoff_amount(when)`. The payer defaults to the borrower and can use their own or joint spendable bank accounts. The lender's prepayment privilege determines capacity, with no lender cap on a credit line up to its payoff amount. Amortizing loans and revolving credit share this interface. A credit line secured by an asset has a credit limit and a link to that asset. The base registers contracted and settlement liabilities with their borrower in `Person.liabilities`.
Debt service partitions contracted payments by their billing asset. The mortgage charge, insurance
and rental-interest treatment retain their billing order, including a rental sale on the last day
of the month. Carried bills roll with interest in the next eligible monthly bill. Assessed tax
settles through the tax policy on its due date. The allocator accepts optional contracted
prepayments. The horizon check preserves assessed tax as a separate cash requirement.

### Accounts

Accounts follow `FinancialAccount`: `deposit`, `withdraw` and `balance`, with growth on `Investment` and contribution room on `TaxAdvantagedAccount`. The base maintains
`Person.accounts` as accounts open, change owner, or leave the simulation. Each account supplies its
own allocation phases, return, capacity and bank funding behavior. Brokerage, TFSA, fixed-income
and reserve draws share the account's cash-draw capability. Restricted positions stay on the
balance sheet and use their scheduled transfers, sale, issue or release rules.

### Benefits

`Person.benefits` holds employer pensions, public pensions, Social Security and annuities.
`Benefit` owns registration, payment and dated scheduling. The forecast uses the same owner's
dated and recurring benefit cash. Programs retain their own eligibility, pricing, indexation
and tax rules. CPP and OAS each accept one entitlement per eligible taxpayer. Employer pension
income in the Ontario engine uses its booked taxable amount as ordinary income.

### People

Each person owns collections of assets, liabilities and accounts. Ownership, including partial or
joint ownership, is recorded on the instance. Ontario uses one return policy per configured
taxpayer. Each taxpayer has their own registered room, income facts, booked tax and settlement
dates. A historical single-policy block still loads. For multiple taxpayers, use a list of settings
with a person ID on each. The spending search changes the selected person's budget and checks the
other taxpayers' billed and terminal obligations.

Two configured Ontario spouses file individual returns. The simplified `rrif_split_fraction`
election applies to eligible ordinary RRIF income at age 65+, limits the transfer to one direction
and 50%, and splits the associated withholding. The pension credit follows each spouse's eligibility.
Each owner retains their own registered room. [CRA pension income splitting](https://www.canada.ca/en/revenue-agency/services/tax/individuals/topics/pension-income-splitting.html).

Set `spousal_contributor` on a spouse-owned RRSP or RRIF to identify the contributing taxpayer.
A dated `rrsp_contribute` uses that taxpayer's bank, available room and elected deduction year.
The annuitant's age governs maturity. A direct transfer from a designated plan carries its
designation to the receiving RRIF. T2205 pools all designated plans for the couple, uses premiums
in cash-year order and applies the pool to RRSP withdrawals before RRIF amounts above each fund's
minimum. The annuitant receives the cash and claims the slip withholding. When a pension split
also applies to mixed eligible and attributed income on the annuitant's RRIF slips, supply the
eligible tax withheld from T1032 line 35 in `eligible_rrif_withholding`. On the contributor's
Ontario policy, `opening_spousal_rrsp` carries outstanding premiums by payment year and opening
withdrawal totals. [CRA T2205](https://www.canada.ca/en/revenue-agency/services/forms-publications/forms/t2205.html),
[ITA s. 146](https://laws-lois.justice.gc.ca/eng/acts/I-3.3/section-146.html),
[ITA s. 146.3](https://laws-lois.justice.gc.ca/eng/acts/I-3.3/section-146.3.html).

On the supporting spouse's Ontario policy, `spouse_credit_years` identifies the years to claim
the ordinary federal and Ontario spouse amounts. Both partners must be living, resident Ontario
taxpayers within the model's income scope. The claim uses the supported spouse's net income
after attribution, pension splitting and RRSP deductions. Disability, caregiver and unused-credit
transfers require other eligibility facts. [CRA spouse amount](https://www.canada.ca/en/revenue-agency/services/tax/individuals/topics/about-your-tax-return/tax-return/completing-a-tax-return/deductions-credits-expenses/line-30300-spouse-common-law-partner-amount.html),
[ITA s. 118](https://laws-lois.justice.gc.ca/eng/acts/I-3.3/section-118.html).

The covered final T1 models individually owned residual bank, brokerage, cash reserves, RRSP,
RRIF and TFSA with a living Ontario estate payer. The default uses taxable brokerage disposition
at market value, ordinary registered income for RRSP and RRIF, and tax-free TFSA value at death.
The explicit `spouse_rollover_at_death` assumption requires qualifying spousal terms for the
covered property, direct RRSP transfer, RRIF successor designation and TFSA successor holder.
The death-year assessment includes the booked CPP and OAS amounts for that month. Minimum tax
is exempt in the death year. Settle April 30 for deaths through October or six months from the
modeled date of death in November and December. The monthly model uses the first of the death
month to set that date. Payment dates omit holiday extensions and tax instalment adjustments.
A death-year joint T1032 election specifies the donor, fraction and eligible months of marriage.
For a surviving donor, enter expected full-year eligible RRIF receipts and their withholding.
The survivor's year-end assessment checks these amounts. The snapshot carries the elected income
and withholding to the surviving taxpayer's individual return.
[CRA death-year pension splitting](https://www.canada.ca/en/revenue-agency/services/tax/individuals/life-events/doing-taxes-someone-died/prepare-returns/report-income/pension-income.html),
[ITA section 60.03](https://laws-lois.justice.gc.ca/eng/acts/I-3.3/section-60.03.html).

For a current-year net capital loss with no outstanding losses from other years, specify
`final_loss_prior_deductions` to use CRA Method B entirely on the final return.
The model subtracts cumulative gains deductions from the allowable loss and preserves the
pre-relief income used for credit and social benefit repayment calculations.
[CRA net capital losses](https://www.canada.ca/en/revenue-agency/services/tax/individuals/life-events/doing-taxes-someone-died/prepare-returns/credits-deductions/net-capital-losses.html),
[ITA section 111](https://laws-lois.justice.gc.ca/eng/acts/I-3.3/section-111.html).

[CRA final returns](https://www.canada.ca/en/revenue-agency/services/tax/individuals/life-events/doing-taxes-someone-died/prepare-returns.html),
[CRA payment dates](https://www.canada.ca/en/revenue-agency/services/tax/individuals/life-events/doing-taxes-someone-died/prepare-returns/filing-deadlines.html),
[ITA section 127.55](https://laws-lois.justice.gc.ca/eng/acts/I-3.3/section-127.55.html).

For additional positions, supply `death_properties` on the deceased's Ontario policy, keyed by
holding ID. Each appraisal states the modeled death date, full CAD market value, adjusted cost base
and disposition treatment. Supported kinds are a personal residence, full rental with no CCA,
settled private shares, equity in a wholly owned corporation and joint Canadian bank or brokerage
accounts passing by survivorship. Joint positions require the deceased's beneficial fraction and a
valuation consistent with the books. The successor takes the resulting basis. Corporate cash and
company liabilities stay with the corporation. A full residence designation affirms eligibility for
all years. A spousal rollover affirms qualifying residence, vesting and transfer. Market-value treatment
of a qualifying spousal transfer represents the per-property election out of the rollover.
[ITA section 70](https://laws-lois.justice.gc.ca/eng/acts/I-3.3/section-70.html).

Optional `estate_t3_periods` describe the Ontario estate's own retained domestic interest and,
for a designated graduated rate estate (GRE), realized net capital gains. Supply consecutive fiscal
ends with a confirmed status and any final distribution date as the last year-end. Ordinary testamentary
trusts use calendar years and the top federal and Ontario trust rates. GREs use the fiscal end year's
federal and Ontario brackets and Ontario surtax for up to 36 months. The projection charges the
estate payer with the trust's assessment at year-end and pays it after 90 days, rolling weekends
to Monday. Enter the underlying estate cash separately. These tax inputs do not generate a distribution.
Beneficiary T3 slips, allocations, foreign income, adjustments for public holidays and other trust
classes need additional facts. Projection years use the taxpayer's explicit rate-vintage assumption.
[CRA T3 filing dates](https://www.canada.ca/en/revenue-agency/services/tax/trust-administrators/t3-return/filing-trust-return/when-file.html),
[CRA T3 trust guide](https://www.canada.ca/en/revenue-agency/services/forms-publications/publications/t4013/t3-trust-guide.html),
[CRA T3ON](https://www.canada.ca/en/revenue-agency/services/forms-publications/forms/t3on.html),
[ITA section 122](https://laws-lois.justice.gc.ca/eng/acts/I-3.3/section-122.html).

Where the estate applies for and receives a qualifying Ontario estate certificate, supply
`estate_certificate.application_date` and `probate_value`. The latter is the death-date value after
probate exclusions and eligible real-property encumbrances. The projection pays $15 per $1,000
or fraction over $50,000 on application. The Estate Information Return due 180 days after issuance
is an administrative filing. [Ontario Estate Administration Tax Act](https://www.ontario.ca/laws/statute/98e34),
[Ontario estate administration tax](https://www.ontario.ca/page/estate-administration-tax).

`optional_t1_assessments` accepts separate externally assessed returns for rights or things,
a partner or proprietor, and income from another person's GRE. State each assessment, its eligible
source IDs, taxable income and payment/refund date. The latter two elections require the prior non-calendar
fiscal year-end. Rights or things require the final notice date to compute the later filing deadline.
The external assessment must allocate income and credits between eligible returns. Source IDs must
be distinct from those on the modeled final return and from each other. Cash receipts are supplied
separately. [CRA optional returns](https://www.canada.ca/en/revenue-agency/services/tax/individuals/life-events/doing-taxes-someone-died/prepare-returns/what-to-file.html),
[CRA credits across returns](https://www.canada.ca/en/revenue-agency/services/tax/individuals/life-events/doing-taxes-someone-died/prepare-returns/credits-deductions.html).

Native snapshots carry active Ontario rental terms, valuation anchors, year-to-date tax facts,
and funded option recognition separately from shares recognized for tax. Opening estate balances
retain their own dates and settle through their payer's assessed tax account.

## Cash flow

- **Surplus:** `Person.cash_allocation` uses the priority-10 `LifeEvents.post_step` slot after
  the month's bills. It runs after earlier-dated post-step events and before last-day events in
  the spec schedule. It allocates cash above tax, the floor, the spending buffer and active
  reserves. Ontario tax is reserved when requested. Other households retain the same unpaid-tax
  share as the month-end prepayment events. The policy estimates tax only when an active target
  has capacity and cash available before the holdback. The buffer multiplies the owner's actual
  settled monthly bills, including one-time spending, housing, scheduled debt service, carried
  bills and tax charged with the month's bills. Each target takes its fraction of the cash still available at its
  turn, limited by the transfer cap, the debt's prepayment capacity or the TFSA owner's shared
  room. Dated reserves include their end date. Target-level reserves apply at that target's turn.
- **Ranking:** Compare expected effective annual rates, highest first, with ties broken by
  target id. Economy-driven rates use configured values, including the configured mean in
  stochastic runs. TFSA uses its expected net growth. Brokerage discounts expected net growth
  by `taxable_fraction × marginal rate` with a default taxable fraction of 0.5. Cash uses the
  balance-weighted expected bank APY discounted by the marginal rate. A target must meet that
  cash rate. Debt scores use effective annual interest × (1 − deductible share × marginal rate).
  Monthly APRs compound monthly. Actual/365 bridge rates use calendar days, with monthly
  compounding for monthly billing or capitalization and simple annual accrual otherwise.
  The interest-free portion of a revolving balance contributes zero to its rate.
  In Ontario the allocator fixes the marginal rate at the first fundable decision of each calendar
  year. It measures the tax change from $100 of ordinary income on the previous year's settled
  return. A model snapshot carries that rate for the opening year even when the prior balance has
  already been paid. If the allocator has already fixed a rate for the snapshot's opening year, the
  snapshot carries that rate. For an opening year without history, scale booked recurring salary,
  net rent, interest and public pensions by 12 divided by the number of simulated months so far.
  When a statement reports salary, interest, CPP or OAS, annualize that stream's combined
  reported and simulated amounts by calendar month. Streams without a statement and rental net
  income use elapsed projection months. Automatic RRIF minimums use the calendar month because
  they catch up to that month on a partial-year start. Lump withdrawals, option benefits and deductions,
  gains, dividends and other booked tax inputs keep their reported amounts. The fallback outside Ontario is 0%.
  An explicit order overrides rate ranking and the cash cutoff.
- **Liquidity reserve:** Optional `cash_allocation.liquidity.lookahead_months` forecasts the
  next N calendar months through the simulation horizon. It protects the largest positive prefix
  sum of scheduled outflows minus scheduled inflows through the last upcoming bill. Active
  earmarks enter that same timeline as outflows at their deadlines. An end-of-month earmark
  follows the combined monthly bills. Amounts due beyond the window remain held in addition to
  the projected peak. Only the RRSP portion of an earmark can overlap a scheduled RRSP contribution,
  matched once by deduction year. The policy's undated RRSP fraction uses December 31 as its
  deadline. The existing earmarks remain a minimum even when scheduled income reduces the
  forecast. Add the cash floor, bill buffer and tax holdback to the larger amount. Apply the
  same calculation with a target's extra earmarks. Check fundability after the forecast before
  fixing the year's marginal rate. A full liability payoff refreshes the forecast for later targets
  in the same phase. The phase retains its original tax holdback.
- **Liquidity forecast inputs:** Use the latest housing costs and scheduled debt payments,
  amortize mortgages from current balances and apply scheduled purchase and renewal terms.
  Monthly bridge billing uses the actual number of days in each forecast month. Active
  Ontario rent and rental operating costs both follow their annual indexation. Use current
  base and category spending, category year windows, scheduled base changes, and scheduled
  one-time and recurring expenses. Regular jobs use current base pay and the latest booked
  take-home ratio, or gross before the first paycheck. Apply scheduled job changes and retirements.
  Pay already booked before an event remains available in that month. New salaries and pay
  changes arrive before the month's bills. Self-employment uses current base receipts less expenses.
  Corporate salary uses scheduled payroll inputs and local year-to-date totals. Canadian pensions
  use their scheduled dates and indexation. Defined-benefit income forecasts year-end service
  from booked work and configured sponsor job dates, then estimates commencement and COLA. The
  forecast includes Social Security based on the booked earnings and known withholding, and annuity
  cash based on payout eligibility, modeled reserve, indexation and scheduled payout.
- **Replacement cash:** `cash_allocation.liquidity.price_replacement_cash` optionally
  extends the forecast through the lookahead window for discretionary liability payments.
  Cash for a projected gap is protected unless the household's withdrawal sequence can
  replace it at an estimated cost at least one basis point below the liability's after-tax
  rate. The priced reserve is layered on top of the dated and bank cash requirements.
  Withdrawal quotes include expected returns, incremental tax, withholding and account
  floors, and deduct scheduled corporate outflows within the window. RRIF minimums already
  due are quoted without an incremental cost. Ontario estimates use scheduled income targets,
  include OAS recovery, and exclude dividend targets when the payer has no available capital
  after scheduled corporate outflows, cross-fiscal-year unaccrued tax and combined corporate
  floors. The optimizer compares policy outcomes over the full horizon.
- **Liquidity forecast inputs for dated cash:** Include scheduled gifts and contribution requests,
  CAD-funded option exercises, purchases of foreign currency, reserve funding and principal releases,
  bridge repayments and the cash portion of mortgage maturity payoffs, preserving intra-day
  schedule order across fixed and dynamic flows. Bank contribution plans
  assume their requests are fully funded. Fractional RRSP requests use booked deductions, stated
  room additions, and the annual dollar cap less pension adjustments where earnings are still
  unknown. Estimate fractional requests independently. Booked tax refunds offset later bills
  without extending the forecast. Payables already covered by the holdback serve as dates without
  adding a second outflow. When holding Ontario tax, a positive current draft balance also anchors
  the forecast on its settlement date.
- **Liquidity forecast limits:** Mortgage estimates use scheduled terms and a flat property-cost
  base. For cash-sized purchases, estimate maximum financing consistent with the minimum down
  payment. The forecast omits closing cash, implicit mortgage insurance for future purchases,
  future home sales and rental conversions, new credit draws, general escalators, bonuses,
  future unbooked Social Security earnings and earnings-test assessments, and benefit changes that
  depend on a future survivor election. Mortgage payoff funding reserves enough
  for the settlement floor after applying direct replacement and any remaining credit. If later
  obligations require cash above that floor, the forecast also reserves the entire unreplaced payoff
  because settlement uses available bank cash before drawing on the bridge. Credit committed to
  direct replacement is deducted from the remaining capacity of the same bridge. Bridge payoff
  quotes use booked balances, subtract earlier projected repayments, and retain the regular
  payment estimate through a partial repayment. Monthly-interest payoff quotes include only the
  unbilled part of the payoff month.
  Reserve releases use principal or the balance already booked at the forecast date. The forecast
  excludes investment returns, planned sales and investment withdrawals, discretionary dividends,
  and future unassessed tax except for the current Ontario draft anchor. Bank-specific and
  contribution-room restrictions continue to apply at payment time.
- **Annual allocation:** An optional taxable `year_end` target at priority 15 sizes its December
  transfer after tax settlement and escalators. It can name a source bank. Each December phase
  computes its holdback once, before its first fundable target. An optional tax-advantaged
  `year_start` target uses the new year's contribution room at priority 10. Separately dated
  contribution plans keep their configured timing. Older specs with a `savings_policy` are read
  as annual allocation targets and snapshots emit `cash_allocation`.
- **Shortfall:** a shortfall is drawn through the household withdrawal waterfall.
- **Dated one-off actions** remain explicit events, for example repaying a bridge loan on a date or making a scheduled prepayment. Don't use events for standing surplus behaviour.

## Checklist for a new asset, liability or account type

- [ ] It subclasses or implements the base type and adds only its own edge-case rules.
- [ ] It appears in the owner's collection, so servicing, sale, the allocator, the waterfall, net worth, reporting and invariants include it without extra code.
- [ ] Its spec entry is configuration only; a second instance needs no new code.
- [ ] Tests show it works in the common flows, not only in isolation.

## Known departures from these principles

The code doesn't follow these principles yet in the following ways. Remove an entry when it's fixed.

- Archived specs can still contain month-end surplus events. The spec reader sizes their payment using the original reserves and executes it through `Liability.prepay`.
- `deductible_share` duplicates eligibility rules from the tax code.
- `CarLoan` has no vehicle asset behind it.
- The insurance model prices active health cost-sharing terms as alternative coverage and applies
  the lowest projected out-of-pocket amount. It caps modeled LTC reimbursements at eligible costs
  still unreimbursed. Native snapshots preserve the outstanding care episode, incurred costs,
  disability payment schedule, policy limits and premium history. Marketplace reconciliation
  groups coverage by calendar month across the tax unit’s policies.
- Ontario estate treatment requires a living payer, explicit appraisals and eligibility facts.
  A partial residence designation, depreciation recapture or terminal loss, private employee option
  benefit, trust interest or annuity entitlement needs property-specific facts beyond the covered holdings.
  GRE loss carrybacks require amended final returns and prior-year loss pools. The tax projection
  accounts for stated retained income and liabilities. A trust cash book, beneficiary allocations
  and an after-tax estate optimization objective remain separate scope.

## Decision log

- **2026-11-29:** Hard fork from upstream. Base classes may be reshaped freely.
- **2026-11-29:** Model everything as collections of generic base types. Common logic goes in the base and edge cases on top.
- **2026-11-29:** A property is one concept with a timeline of events (buy, live in, convert to rental, optionally sell). Without a sale, it's held to the horizon.
- **2026-11-29:** Planned bases: a single cash allocator for surplus from any source, a `Liability` base and a thin `Asset` base.
- **2026-11-29:** The allocator's default order ranks targets by after-tax cost, with an explicit override. By default it keeps only the cash floor; a buffer of months of spending is a setting, default 0.
- **2026-11-29:** Opt-in liquidity reserves cover the peak funding gap through scheduled bills. The spending buffer uses actual monthly bills.
