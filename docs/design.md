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

An asset has a value, a growth or depreciation rule, and the liabilities secured on it. `sell()` pays off those liabilities out of the proceeds, applies the asset's tax treatment, and banks the net amount. Banked proceeds then go to the cash allocator like any other surplus. An asset with no sale is held to the horizon and counted at its value there. `Home` will be the first implementation; vehicles and other properties will use the same path.

### `Liability`

A liability has a balance, an interest rate and an after-tax cost that reflects its deductible share. Its interface is `service_month()`, `prepay_capacity(when)`, `prepay(amount, when, payer=)` and `payoff_amount(when)`. The payer defaults to the borrower and can use their own or joint spendable bank accounts. The lender's prepayment privilege determines capacity, with no lender cap on a credit line up to its payoff amount. Amortizing loans and revolving credit share this interface. A credit line secured by an asset has a credit limit and a link to that asset. Every liability, mortgages included, appears in `Person.liabilities`, and each is serviced exactly once.

### Accounts

Accounts follow `FinancialAccount`: `deposit`, `withdraw` and `balance`, with growth on `Investment` and contribution room on `TaxAdvantagedAccount`. Every account the allocator or the waterfall may use must work through that interface.
`CashFundingSource.funding_quotes()` exposes the spendable proceeds and after-tax cost of drawing
cash. Financial accounts and corporate distributions use the same interface. A position with
several withdrawal buckets can quote each one separately.

### People

Each person owns collections of assets, liabilities and accounts. Ownership, including partial or joint ownership, is recorded on the instance. Tax attribution follows it.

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
  An explicit order overrides rate ranking and the bank-rate cutoff on genuine surplus.
- With liquidity enabled, cash inside the projected ordinary-bill requirement
  has a **replacement cost**. Walk the configured withdrawal tiers above their floors and quote the
  cheapest eligible balances within each tier. Permit a transfer into that cash only as far as the
  tiers whose cost the target exceeds. A target must also beat the bank rate on replacement cash.
  Compare cash beyond projected needs with the bank rate. The economic forecast runs through the
  look-ahead window even in months without a dated obligation. The bank-only reserve remains binding.
  Compare replacement rates to one basis point. This treats one-time draw taxes as a first-year cost
  alongside one year of expected net growth, without modeling reinvestment or a future sale.
- The **funding quotes** use expected net growth and the position's tax treatment. TFSA and
  qualified Roth cash gives up sheltered growth. Brokerage uses booked average embedded gains
  and the marginal capital-gains rate. Fixed income includes lost net yield, redemption
  penalties and tax on embedded interest or gains. Deferred accounts include lost growth plus
  the positive difference between tax at the replacement bracket and the planned withdrawal
  bracket, scaled per after-tax dollar. Withholding reduces the cash available at payment time.
  For Ontario, estimate the planned registered bracket at the scheduled registered-income
  target, before dividends fill the remaining bracket. Price replacement at the full
  taxable-income target, reconstructing its ordinary-income and dividend mix. Use the highest
  ordinary marginal estimate among the projected tax years. This uses $100 tax increments
  and configured year-specific rates. It does not project the exact draw date, all future
  credits, OAS recovery or which later withdrawal is displaced. Without targets, use the
  allocation marginal rate for both brackets. Outside Ontario, use current modeled tax for
  the marginal preview and assume no planned bracket difference. Corporate quotes use the
  shareholder's marginal dividend tax plus expected deposit yield after nonrefundable
  corporate interest tax. Booked eligible corporate capacity excludes committed forecast debits.
  Prescribed penalties and tracked basis modify the estimates for US retirement accounts.
- The **liquidity reserve** option `cash_allocation.liquidity.lookahead_months` forecasts
  the next N calendar months within the simulation. The forecast can reach past that window
  to a scheduled RRSP contribution matched to an active earmark by deduction year. Through
  the final bank-only obligation, reserve cash for projected bills net of scheduled inflows.
  The waterfall spends the bank balance first, so ordinary deficits can drain cash needed
  for an RRSP contribution, cash-funded closing, or other bank-only payment even when the
  household has investments. Bills after that obligation can use the waterfall. Reduce their
  peak cash need by booked funding quotes above withdrawal floors. Emergency reserves
  stay out of that basic capacity forecast. They can still quote a cost for replacement cash at their place in the waterfall. With no bank-only obligation,
  the same rule applies to the entire forecast. Payables covered by the tax holdback can
  anchor the projection without a second outflow.
- Active **earmarks** enter the forecast at their deadlines. An end-of-month
  earmark follows the monthly bills. Earmarks outside the projected window are held in full.
  Only an earmark's RRSP portion can overlap a scheduled RRSP request, once per deduction
  year. A flat earmark ending the day before a cash-funded closing overlaps the closing's
  modeled cash requirement up to the smaller amount. Existing earmarks still set a minimum reserve.
  Add the cash floor, bill buffer and tax holdback. Apply the same calculation with each
  target's extra earmarks. When a target clears a liability, refresh the forecast for later
  targets in the same pass and update the logged reserve and surplus. Keep the phase's tax estimate fixed.
- For **regular income and expenses**, use the latest housing costs and scheduled debt payments.
  Amortize mortgages from booked balances and apply scheduled purchase and renewal terms.
  Monthly bridge billing uses the forecast month's actual days. Active Ontario rent and
  rental costs follow their annual indexation. Use current base and category spending, category
  year windows, scheduled base changes, and dated expenses. Regular jobs use current base pay
  and the latest booked take-home ratio, or gross before the first paycheck. Pay already
  booked before a scheduled job change remains available that month. Self-employment
  uses current base receipts less expenses. Corporate salary uses scheduled payroll
  inputs and projected year-to-date totals. Canadian pensions use their scheduled dates,
  indexation and withholding. Vested defined-benefit pensions with monthly payments start
  at the modeled commencement month with current accrued benefits and applicable reductions.
- **Dated cash flows** include scheduled gifts, contribution requests, CAD-funded option
  exercises, currency conversions and reserve transfers. Share-sale claims add cash on the
  settlement date at the stated settlement FX rate after deducting fees from the sale
  proceeds, when paid to a spendable CAD bank. Currency sales add the stated units times the CAD rate. Reserve releases use funded
  principal or the balance already booked. Forecast fixed and year-to-date-target corporate
  dividends using scheduled amounts and booked payments. Capped requests account for
  corporate withdrawal floors, open payables, booked unaccrued tax across fiscal year-end,
  and preceding scheduled employer payroll cost, gifts, dividends and negative operating cash.
  Same-day fixed and dynamic flows follow the event sequence. Unbooked taxable receipts use
  incremental taxes at forecast receipt, based on booked tax inputs and scheduled RRSP
  deductions where available. A future Ontario year starts from its own rates and the known
  taxable receipts in the projection. Share-sale gain uses booked average basis where available,
  and a taxable home sale uses projected basis and disposition costs. Settled or booked income
  already appears in the tax forecast or the allocator's tax holdback. Bank contribution plans assume requested amounts are funded. Fractional RRSP
  requests estimate separately from booked deductions, stated room additions, and the
  annual cap less pension adjustments where earnings remain unknown.
- For **real estate**, project cash-funded closings from minimum required equity, stated costs,
  configured transfer tax and the required retained cash. Estimate sale proceeds from the
  lower of the booked or scheduled valuation and its expected value. Include selling costs,
  projected mortgage principal and secured-line payoffs. Same-day sales can finance the
  next purchase when scheduled first. Estimate the optional down payment from that day's
  net proceeds and cap extra down payments by the cash available from the sale. Remove sold property costs and apply scheduled Ontario rental conversions.
  A last-day Ontario rental sale still includes that month's rent, operating and mortgage
  payments. At mortgage maturity, apply direct replacement first and then remaining bridge
  credit. Bridge payoff quotes include dated draws, the maximum draw at cash-first maturity,
  and earlier repayments. Forecast additional interest on those changes using actual days/365.
  At a linked sale or full repayment, excess cash used at maturity reduces the later payoff
  by the same amount. Count that cash once unless a bank-only payment intervenes.
  Monthly-interest quotes include the unbilled part of the payoff month.
- The **forecast** uses booked balances and deterministic estimates. Sale
  estimates protect against assuming future gains. A stochastic decline can still lower
  the realized proceeds below the forecast. It omits general escalators, future implicit
  mortgage insurance, unscheduled credit draws, pension service accrual and
  lump sums, bonuses, Social Security, investment returns, unscheduled asset sales,
  registered withdrawals, dividends sized to taxable income as cash receipts, and future
  unassessed tax beyond estimates for included receipts.
  A positive current Ontario draft balance can anchor the forecast on its settlement date.
  Bank-specific funding and contribution-room restrictions apply when payments execute.
- **Year-end sweep:** An optional taxable `year_end` target at priority 15 sizes its December
  transfer after tax settlement and escalators. It can name a source bank. Each December phase
  computes its holdback once, before its first fundable target. Separately dated contribution
  plans keep their configured timing.
- **Shortfall:** a shortfall is drawn through the household withdrawal waterfall.
- **Dated one-off actions** remain explicit events, for example repaying a bridge loan on a date or making a scheduled prepayment. Don't use events for standing surplus behaviour.

## Checklist for a new asset, liability or account type

- [ ] It subclasses or implements the base type and adds only its own edge-case rules.
- [ ] It appears in the owner's collection, so servicing, sale, the allocator, the waterfall, net worth, reporting and invariants include it without extra code.
- [ ] Its spec entry is configuration only; a second instance needs no new code.
- [ ] Tests show it works in the common flows, not only in isolation.

## Known departures from these principles

The code doesn't follow these principles yet in the following ways. Remove an entry when it's fixed.

- Mortgages are serviced through `Home` and are left out of `Person.all_debts`.
- `Person.liabilities` omits unpaid bills carried in `person.debt` and accrued `TaxDue`. `outstanding_debt_balance` still reads mortgages through `self.homes`.
- Month-end `prepay_surplus` events still target `Mortgage` and `DatedBridgeLine` separately.
- `HomeEquityLine` and `DatedBridgeLine` each implement `sale_payoff_amount`, and `Home.sell` reads `mortgage.principal` directly. The `Asset` sale path should use `payoff_amount` for all secured liabilities.
- `deductible_share` duplicates eligibility rules from the tax code.
- There's no `Asset` base. `Home` holds a single mortgage. Collateral is linked separately on `HomeEquityLine.secured_by` and on the bridge's `home` and `rental_home`.
- `CarLoan` has no vehicle asset behind it.
- `SavingsPolicy` still sweeps into one target within a year window. It and the month-end surplus prepayment events remain available alongside `CashAllocationPolicy`.
- `OntarioRetirementPolicy` supports one taxpayer.

## Decision log

- **2026-11-29:** Hard fork from upstream. Base classes may be reshaped freely.
- **2026-11-29:** Model everything as collections of generic base types. Common logic goes in the base and edge cases on top.
- **2026-11-29:** A property is one concept with a timeline of events (buy, live in, convert to rental, optionally sell). Without a sale, it's held to the horizon.
- **2026-11-29:** Planned bases: a single cash allocator for surplus from any source, a `Liability` base and a thin `Asset` base.
- **2026-11-29:** The allocator's default order ranks targets by after-tax cost, with an explicit override. By default it keeps only the cash floor; a buffer of months of spending is a setting, default 0.
- **2026-11-29:** Opt-in liquidity reserves cover the peak funding gap through scheduled bills. The spending buffer uses actual monthly bills.
