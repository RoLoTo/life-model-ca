# Configure an Ontario household

Start with a copy of the synthetic spec from the [Ontario quickstart](ontario-quickstart.md).
Keep private specs and outputs in the git-ignored `my-models/` directory. Use synthetic inputs
in shared examples, tests and support requests.

1. Set the opening month and final year in `meta`. Record opening balances, cost bases,
   debts and year-to-date tax inputs as of that starting point. Enter growth and tax
   indexation explicitly when they matter to the projected years.
2. Set `meta.ontario_retirement_tax` for the Ontario taxpayer. For multiple taxpayers,
   use a list with an `owner` ID on each policy. Each taxpayer has their own income,
   registered room, return and settlement schedule. Define relationships in the shared
   spec and supply any supported spouse elections explicitly.
3. Use stable IDs for funding accounts, properties and liabilities. Put dated actions under
   `events`, standing surplus targets in the person's `cash_allocation`, and shortfall
   priorities in the household `withdrawal_order`.
4. Validate, run with strict checks, and inspect each relevant year. Review warnings,
   tax and cash settlement dates, debt balances, and any shortfalls before comparing changes.

Use the [household spec reference](household-spec.md) for field names and the
[units guide](units-and-conventions.md) for rates, time periods and dollars.

## Supported configurations

| Scenario | Start here |
| --- | --- |
| Ontario working household, employee options, private shares or USD cash | [Working income and CCPCs](ontario-working-income.md) |
| Wholly owned CCPC with covered payroll, interest and dividends | [Working income and CCPCs](ontario-working-income.md#wholly-owned-corporation-and-payroll) |
| Individual or spouses with registered accounts | [Registered accounts](registered-accounts.md) |
| Retirement with CPP, OAS, RRIF income and covered spouse elections | [Retirement income and tax](ontario-retirement-tax.md) and [taxpayer design notes](design.md#people) |
| Purchase, renewal, bridge borrowing or conversion to a full residential rental | [Property, mortgages and debt](ontario-housing.md) |
| Covered final T1, estate liabilities and spousal rollover assumptions | [Taxpayer and estate design notes](design.md#people) |

The Canadian path models federal and Ontario rules for the covered inputs.
Other provinces and cross-border returns are outside this path. Foreign-currency
cash and share events require the stated FX inputs. Corporate ownership,
income and tax support is limited to the cases described in the working-income guide.
Tax years beyond the available tables require an explicit projection assumption.
The shipped U.S. workflows use their own rules. See [inherited U.S. compatibility](inherited.md).
