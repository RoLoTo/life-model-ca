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

### People

Each person owns collections of assets, liabilities and accounts. Ownership, including partial or joint ownership, is recorded on the instance. Tax attribution follows it.

## Cash flow

- **Surplus:** `Person.cash_allocation` uses the priority-10 `LifeEvents.post_step` slot after
  the month's bills. It runs after earlier-dated post-step events and before last-day events in
  the spec schedule. It allocates cash above tax, the floor, the spending buffer and active
  reserves. Ontario tax is reserved when requested. Other households retain the same unpaid-tax
  share as the month-end prepayment events. The policy estimates tax only when an active target
  has capacity and cash available before the holdback. The buffer uses monthly base and active
  recurring category spending, excluding one-time expenses and separately billed costs such as
  housing and debt service. Each target takes its fraction of the cash still available at its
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
  In Ontario the policy fixes the marginal rate at the first fundable decision of each calendar
  year. It measures the tax change from $100 of ordinary income on the previous year's settled
  return. In the opening year it scales income booked on the current draft return by 12 divided
  by the calendar month, holding tax rules and booked deductions fixed. The fallback outside
  Ontario is 0%. An explicit order overrides rate ranking and the cash cutoff.
- **Year-end sweep:** An optional taxable `year_end` target at priority 15 sizes its December
  transfer after tax settlement and escalators. It can name a source bank. December's phases
  share the holdback computed before the first fundable phase. Separately dated contribution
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
