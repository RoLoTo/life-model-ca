# Life Model Canada

`life-model-ca` is an independent fork for monthly household financial projections.
Its Canadian tax and cash-flow workflows model Ontario residents, including households with
multiple configured Ontario taxpayers. They cover Canadian working and retirement income,
registered and taxable accounts, property and debt, and selected transactions for a wholly
owned CCPC. See [Ontario household configurations](docs/ontario-households.md) for the
supported cases and assumptions.

## Start with Ontario

1. [Install from this fork](docs/install.rst) with Python 3.12 or newer.
2. [Run the synthetic Ontario quickstart](docs/ontario-quickstart.md) and inspect its tax,
   cash-flow and account records.
3. [Search and replay a synthetic plan](docs/ontario-optimization.md) when comparing
   housing, financing and withdrawal choices.

## Task guides

- [Configure an Ontario household](docs/ontario-households.md)
- [Model working income, employee equity and a CCPC](docs/ontario-working-income.md)
- [Set up RRSP, RRIF and TFSA accounts](docs/registered-accounts.md)
- [Project CPP, OAS and retirement income](docs/ontario-retirement-tax.md)
- [Model property, mortgages and bridge debt](docs/ontario-housing.md)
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
