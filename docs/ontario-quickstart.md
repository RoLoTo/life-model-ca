# Ontario quickstart

Can a fictional Ontario retiree cover C$2,000 a month for two years? **Yes, in
this projection.** The model covers the requested spending in 2026 and 2027,
and the bank balance at the end of 2027 is C$14,041.

In this guide you run the projection, find the retiree's tax bill in the
results, then raise the budget and see how much cushion is left. It uses one
synthetic spec and three `life-model` commands.

## Run the projection

The [retirement example](../examples/canada/ontario-retirement-2026.json) uses
these starting assumptions.

| Input | Assumption |
| --- | --- |
| Person and period | An Ontario resident, age 71 at the start of 2026, modeled through December 2027 |
| Opening balances | C$1,000 in the bank and C$600,000 in a registered retirement income fund (RRIF) |
| Living expenses | C$24,000 per year, with no spending growth |
| Income and growth | RRIF withdrawals fund spending. The example assumes no wages, public pensions, bank interest or investment growth. |
| Taxes | The example uses 2026 tax parameters in both years and sets a payment date for each assessment. |

From the repository root, with Life Model Canada [installed](install.rst) and
the virtual environment active, run:

```sh
spec=examples/canada/ontario-retirement-2026.json
out=$(mktemp -d)
life-model validate "$spec"
life-model run "$spec" --seed 1 --checks strict --out "$out"
```

The report shows C$48,000 in total spending and no bills carried as debt.
Amounts in this guide are nominal Canadian dollars. Balances in the tables
are rounded to the nearest dollar.

Open `result.json` in the output directory and look under
[`canadian_tax_returns`](outputs.md#canadian-tax-returns). The 2027 return
shows C$1,089.89 outstanding and a modeled payment date in 2028. The closing
bank balance is measured before that payment.

## Change one spending decision

What if the retiree spends C$2,500 a month? In the same shell, change annual
spending to C$30,000 and use the same seed:

```sh
life-model compare "$spec" --seed 1 --checks strict \
  --set 'people[synthetic].spending.amount_annual=30000'
```

| Projected result | C$2,000 per month | C$2,500 per month |
| --- | ---: | ---: |
| Total living expenses, 2026–2027 | C$48,000 | C$60,000 |
| Bank balance at the end of 2027 | C$14,041 | C$2,041 |
| Net worth at the end of 2027 | C$550,581 | C$538,581 |
| Years with bills carried as debt | 0 | 0 |

Both budgets are funded over the modeled two years. The higher budget uses
C$12,000 more of the bank balance over that period. The model schedules the
same 2027 tax payment in both runs. Compare the remaining cash with that
payment when reading the year-end results.

## Continue from here

- **Does the plan survive a rate shock?** [Compare several housing and funding
  choices at once](ontario-optimization.md#joint-search) and see what happens when
  a higher mortgage rate threatens the spending budget.
- **What about CPP and OAS?** Add public pensions and OAS recovery with
  [retirement income and tax](ontario-retirement-tax.md#cpp-and-old-age-security).
- **Ready for your own household?** [Configure an Ontario household](ontario-households.md)
  in the git-ignored `my-models/` directory, and look up fields in the
  [household schema](household-spec.md).
- **Still working, with equity or a corporation?** [Run the employee equity and
  corporation example](ontario-integrated-example.md) to follow option funding,
  share proceeds and dividends in one projection.
