# Life Model Canada

## Can an Ontario retiree cover C$2,000 a month?

In this two-year synthetic projection, **yes**. Withdrawals from a retirement
income fund cover living expenses, and the model carries no unpaid bills as debt.

| Requested spending | Time modeled | Bank balance at the end |
| --- | --- | --- |
| C$2,000 a month | 2026–2027 | C$14,041 |

Amounts are nominal Canadian dollars, rounded to the nearest dollar.
The bank balance is before a modeled tax payment scheduled in 2028.

1. [Install from this fork](docs/install.rst) with Python 3.12 or newer.
2. [Run the retirement example and change one spending decision](docs/ontario-quickstart.md).
3. [Compare housing plans against a higher-rate test](docs/ontario-optimization.md#joint-search).

Life Model Canada projects household cash flows, balances and taxes month by
month. Its Canadian tax and cash-flow workflows cover
[Ontario households](docs/ontario-households.md).

## Task guides

- [Configure an Ontario household](docs/ontario-households.md)
- [Model working income, employee equity and a CCPC](docs/ontario-working-income.md)
- [Set up RRSP, RRIF and TFSA accounts](docs/registered-accounts.md)
- [Project CPP, OAS and retirement income](docs/ontario-retirement-tax.md)
- [Model property, mortgages and bridge debt](docs/ontario-housing.md)
- [Run an example with employee equity and a corporation](docs/ontario-integrated-example.md)
- [Browse the synthetic Ontario specs](examples/canada/README.md)

## Reference

- [CLI, Python functions and MCP](docs/cli.md)
- [Household schema](docs/household-spec.md) and [units](docs/units-and-conventions.md)
- [Outputs](docs/outputs.md) and [reconciliation and invariant checks](docs/reconciliation.md)
- [Configuration and scenarios](docs/configuration.md)
- [Sphinx documentation index](docs/index.rst)

## Inherited U.S. compatibility

The fork retains the U.S. simulation path, tutorials, dashboard, notebook and research
tooling. See [inherited U.S. compatibility](docs/inherited.md).

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup and [AGENTS.md](AGENTS.md)
for repository guidance. The distribution and CLI are named `life-model`. Python imports
use `life_model`.

This fork is based on [Life Model by Spencer Williams](https://github.com/sw23/life-model)
and is distributed under the [MIT license](LICENSE).
