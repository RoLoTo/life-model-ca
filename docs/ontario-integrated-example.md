# Ontario example with employee equity and a corporation

After the [retirement quickstart](ontario-quickstart.md), try a household with employee equity
and a corporation. From the repository root, with the fork [installed](install.rst) and the virtual
environment active, run the [synthetic integrated spec](../examples/canada/ontario-projection.json).

```sh
spec=examples/canada/ontario-projection.json
out=$(mktemp -d)
life-model validate "$spec"
life-model run "$spec" --seed 1 --checks strict --collect month --collect-positions --out "$out"
```

The spec starts in December 2026 and runs through 2027. It funds an employee option
exercise in USD, recognizes the benefit the following month, and settles the share sale.
It also books corporate interest and a dividend, converts an RRSP to a RRIF, and
withdraws registered income.

Open `result.json` in the output directory. Inspect `canadian_tax_returns` for Ontario
personal tax by year, `ledger` for the flows that changed balances, and `monthly_positions`
for signed closing balances by account. Strict checks verify engine invariants during the
run. See the [outputs glossary](outputs.md#canadian-tax-returns) for record details.

See [modeling working income and employee equity](ontario-working-income.md)
for the inputs used in these transactions.
