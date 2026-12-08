# Life Model Canada

**See how one money decision changes the rest of an Ontario household’s plan.**

Life Model Canada projects an Ontario household's cash flow, balances and personal
tax one month at a time. You describe the household in a YAML or JSON file, run it,
then change one decision and see how it affects cash, taxes, mortgage debt and
net worth. Every dollar the model moves goes into a ledger you can
inspect. Strict checks confirm that no money appears or disappears along the way.

## Questions you can put to it

| If you're wondering… | Start here |
| --- | --- |
| Can RRIF withdrawals cover C$2,000 a month, and what's left after the tax bill? | [Retirement quickstart](docs/ontario-quickstart.md) |
| Move in spring or autumn? Take a 20- or 25-year repayment period? Draw on the TFSA or the RRSP first? Which plan still works if the mortgage rate is 6%? | [Joint search](docs/ontario-optimization.md#joint-search) |
| Will cash cover the mortgage at maturity, or do I need the bridge line? | [Mortgage payoff](docs/ontario-housing.md#mortgage-payoff-at-maturity) and [bridge credit](docs/ontario-housing.md#approved-bridge-credit) |
| How much does Toronto's municipal land transfer tax add at closing? | [Closing costs](docs/ontario-housing.md#ontario-and-toronto-closing-costs) |
| How do CPP, OAS and RRIF income land on one return, including OAS recovery? | [CPP and OAS](docs/ontario-retirement-tax.md#cpp-and-old-age-security) |
| Can dividends from my own corporation cover household shortfalls before I touch the RRSP? | [Corporate dividends](docs/ontario-working-income.md#corporate-dividends-for-household-shortfalls) |
| What happens to cash and tax when I exercise options with USD and sell the shares later? | [Employee equity and corporation example](docs/ontario-integrated-example.md) |
| What changes if I turn the house into a rental? | [Rental conversion](docs/ontario-housing.md#convert-a-home-to-a-rental) |

Every example in this repository uses a synthetic household. Run any of them
yourself and compare your results with the guides.

## Can a retiree spend C$2,000 a month?

A fictional Ontario resident, age 71, starts 2026 with C$1,000 in the bank and
C$600,000 in a RRIF. They spend C$24,000 a year. Install the fork with Python 3.12
or newer to run [the example](examples/canada/ontario-retirement-2026.json).

```sh
git clone https://github.com/RoLoTo/life-model-ca.git
cd life-model-ca
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .

spec=examples/canada/ontario-retirement-2026.json
life-model run "$spec" --seed 1 --checks strict --out "$(mktemp -d)"
```

**Yes, for both years modeled.** RRIF withdrawals fund the spending, and no bill is
carried as debt. Try a C$2,500 monthly budget with the same starting balances.

```sh
life-model compare "$spec" --seed 1 --checks strict \
  --set 'people[synthetic].spending.amount_annual=30000'
```

| End of 2027 (nominal CAD) | C$2,000 a month | C$2,500 a month |
| --- | ---: | ---: |
| Bank balance | C$14,041 | C$2,041 |
| Net worth | C$550,581 | C$538,581 |
| Years with bills carried as debt | 0 | 0 |

Both budgets cover two years of expenses. With the higher budget, C$2,041 remains
in the bank before the C$1,089.89 tax payment scheduled for 2028. The
[quickstart](docs/ontario-quickstart.md) walks through finding that balance in the
tax records.

## Stress-test decisions that interact

Some choices only make sense together. The move date, the mortgage and the order
of withdrawals all compete for the same cash. The
[joint search](docs/ontario-optimization.md#joint-search) tries every combination for a
synthetic retiree who sells one home and buys another in 2027. Each plan must still
fund at least C$105,990 of spending if the mortgage rate rises from 2% to 6%.

| Measure | Result |
| --- | --- |
| Plans tested | 8 |
| Plans that pass at 6% | 2 |
| Winner | April move, 20-year repayment period, TFSA before RRSP |
| Winner's spending at 2% / 6% | C$107,334 / C$105,992 |

The winner clears the bar by C$2. Raise the minimum by C$10 and no plan qualifies.
The search saves the inputs and results in an archive you can
[replay](docs/ontario-optimization.md#replay-a-search-archive).

## What you get back

- **A yearly summary.** It shows income, taxes, spending, housing, bank balance,
  debt and net worth, and lists any years with unpaid bills.
- **Ontario tax returns.** Each year's federal and Ontario tax, health premium,
  OAS recovery and minimum tax appear with the balance due and its settlement date
  ([fields](docs/outputs.md#canadian-tax-returns)).
- **A cash-flow ledger.** Every money movement is recorded with its source and
  destination ([ledger](docs/outputs.md#cash-flow-ledger)).
- **Month-end balances.** Use `--collect month --collect-positions` to see each
  account's balance at the end of every month.
- **Machine-readable output.** Every command takes `--json`. The same runs are
  available as [Python functions and an optional MCP server](docs/cli.md).

## Ontario model coverage

The Canadian path applies federal and Ontario rules to the following areas.

- **Retirement.** RRSP, RRIF and TFSA accounts, RRIF minimums, TFSA room, CPP,
  OAS and OAS recovery.
- **Housing.** Purchases, Ontario and Toronto land transfer tax, semiannual
  mortgage quotes, renewals, prepayment privileges, bridge lines, rental conversion
  and principal residence sales.
- **Work and equity.** Employment income, employee options, private share sales,
  USD cash and minimum tax.
- **Corporations.** A wholly owned CCPC with payroll, small-business and
  passive-interest tax, non-eligible dividends and dividend refunds.

Other provinces, cross-border returns, GIS and eligible dividends are outside its
scope. Built-in tax tables cover 2026 and 2027. A longer projection needs an
explicit assumption for later years. You supply CPP and OAS amounts, growth rates
and settlement dates. The model projects the resulting cash flows and taxes. The
[household guide](docs/ontario-households.md#supported-configurations) lists the
supported configurations.

**Keep real numbers private.** Put your own household files in the git-ignored
`my-models/` directory. Use synthetic inputs in anything you share.

## Guides

- [Install](docs/install.rst) and [run the retirement quickstart](docs/ontario-quickstart.md)
- [Configure an Ontario household](docs/ontario-households.md)
- [Model working income, employee equity and a CCPC](docs/ontario-working-income.md)
- [Set up RRSP, RRIF and TFSA accounts](docs/registered-accounts.md)
- [Project CPP, OAS and retirement income](docs/ontario-retirement-tax.md)
- [Model property, mortgages and bridge debt](docs/ontario-housing.md)
- [Search and replay joint decisions](docs/ontario-optimization.md)
- [Browse the synthetic Ontario specs](examples/canada/README.md)

## Reference

- [CLI, Python functions and MCP](docs/cli.md)
- [Household schema](docs/household-spec.md) and [units](docs/units-and-conventions.md)
- [Outputs](docs/outputs.md) and [reconciliation and invariant checks](docs/reconciliation.md)
- [Configuration and scenarios](docs/configuration.md)
- [Sphinx documentation index](docs/index.rst)

## Inherited U.S. compatibility

The fork retains the U.S. simulation path, tutorials, dashboard and research
tooling. See [inherited U.S. compatibility](docs/inherited.md).

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup and [AGENTS.md](AGENTS.md)
for repository guidance. The distribution and CLI are named `life-model`. Python imports
use `life_model`.

This fork is based on [Life Model by Spencer Williams](https://github.com/sw23/life-model)
and is distributed under the [MIT license](LICENSE).
