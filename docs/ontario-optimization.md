# Ontario optimization and replay

The [retirement quickstart](ontario-quickstart.md) compares one change at a
time. Here, a different synthetic retiree compares a move date, a mortgage
repayment period and the order of account withdrawals together.

## Joint search

**Which plan supports the most spending if it also has to work at a higher
mortgage rate?** The [example household](../examples/canada/joint-optimizer-household.yaml)
models one year, 2027. Its [search request](../examples/canada/joint-optimizer-search.yaml)
tests eight combinations. The base mortgage rate is 2%, and the higher-rate
scenario uses 6%. Each plan has to cover at least C$105,990 of spending in the
higher-rate scenario to qualify.

The first run uses the shipped minimum. The second changes only that minimum
to C$106,000. Run both from the repository root in the same shell with the
[installed fork](install.rst) and virtual environment active.

```sh
workspace=$(mktemp -d)
archive="$workspace/joint-search"
household=examples/canada/joint-optimizer-household.yaml
request=examples/canada/joint-optimizer-search.yaml

life-model optimize "$household" --search "$request" --out "$archive"

sed 's/minimum_spending: 105990/minimum_spending: 106000/' "$request" > "$workspace/higher-floor.yaml"
life-model optimize "$household" --search "$workspace/higher-floor.yaml" --out "$workspace/higher-floor"
```

| Result in 2027 (nominal CAD) | Shipped request | Higher minimum |
| --- | --- | --- |
| Required spending at 6% | C$105,990 | C$106,000 |
| Plans that qualify | 2 of 8 | 0 of 8 |
| Selected plan | April move, 20-year repayment period, TFSA before RRSP | No qualifying plan |
| Selected plan's spending at 2% | C$107,334 | — |
| Selected plan's spending at 6% | C$105,992 | — |

The search ranks qualifying plans by spending in the base case. The chosen
plan clears the shipped minimum by C$2. Raising the minimum leaves every
plan below the required spending level at 6%. Both runs evaluate the same
eight plans. These results apply to this one-year scenario and its
[year-end cash requirements](#retirement-spending-search).

Open `search-result.json` in each output directory. Under `candidates`,
compare the spending results for `base` and `higher_mortgage_rate` and
check `qualifies`. The shipped winner's base case is limited by the
year-end cash reserve, which includes cash set aside for the mortgage
balance still recorded at year end.

### Search settings

Pass the household spec and a separate YAML or JSON request with `--search`.
Use `sampler: grid` to walk the configured choices in order or install the optional
`optimize` extra from the checkout (see [Installation](install.rst)) and use `sampler: tpe` for seeded proposals. `budget` limits the
number of distinct plans evaluated. By default both samplers score every proposed plan and scenario
at whole-dollar resolution and use one worker.

Set `resolution_cad` above 1 for a faster initial spending bracket. A bounded grid then samples
the catalog across all axes and refines leading combinations with adjacent single-axis and paired
changes. An exhaustive grid keeps whole-dollar scoring. `workers` controls ordered process batches.
TPE proposals are repeatable for the same seed and batch settings.

Set `finalists` to shortlist leading plans after downside screening. The optimizer rechecks the
shortlist at whole-dollar resolution and can check additional candidates when the initial shortlist
fails verification. Only an exact result can qualify. The output reports `verified_count`, and a
candidate outside exact verification has `qualifies: null` and only its initial base score.
The result is complete when every configured candidate was verified. Omit `finalists` to verify
all proposed candidates. The winner's budgets for the base case and each required downside are
replayed with strict conservation checks.

`--out` writes an optimizer archive to an empty directory, including
`search-result.json`, the original household and request, and the running
engine's source and dependency pins. The result includes the winner's
native spec before adding its living budget. Keep household archives in
a private directory.

## Replay a search archive

Run these commands in the same shell, with the virtual environment active.
Use the Python version, platform, architecture and packages recorded in the archive. The bundled executable launcher checks file integrity
before loading the archived runtime. Establish authenticity through a trusted source.

```sh
python -I "$archive/replay.py" --check
python -I "$archive/replay.py" --output "$workspace/replayed-search"
python -I "$archive/replay.py" --mode winner --output "$workspace/verified-winner"
```

Search mode repeats the recorded proposals and exact verification using the
archived household and settings. Winner mode verifies only the recorded
plan and its scenario results. Use search mode to reproduce a no-winner
archive. Both modes write to a new directory outside the archive.

## Python search interfaces

In Python, use `life_model.optimize.load_request(path)` and
`life_model.optimize.optimize(spec, request)` for the same search. For a custom
search space or evaluator, `life_model.search_pipeline.SearchPipeline` accepts
a decision-to-candidate compiler and a `ScenarioEvaluator` that scores ordered
batches. It runs grid refinement or Optuna phases, optionally polishes proposed
decisions, and screens and verifies finalists. The caller supplies its scenario
names and floors, evaluation and ranking hooks, and any refinement rules.
`life_model.search.evaluate_ordered` can send serializable tasks to a caller-managed
executor while preserving candidate order.

## Retirement spending search

The spending search funds the horizon's unpaid personal tax, every personal
debt on the balance sheet, and any ending cash reserve through the household's
`withdrawal_order` on December 31 of the final year, before that year's return
is settled. Each source is drawn in turn, and taxable draws are taxed on the final return. A budget is feasible
when that payment is covered, so the search can identify the largest feasible budget within the supplied bound. `ending_sources` reports what each source still holds,
and `ending_liabilities` the debts the ending cash covers.
Assets outside the waterfall, such as homes, retain their modeled values.

Pass `ending=EndingTargets(sources=..., debts=...)` to keep balances or
leave debts owing at the horizon. `sources` maps waterfall sources to the
balance to keep: a bank target adds to the ending cash, and a corporation's
target is its remaining dividend capacity. `debts` maps debt ids to the amount
that may remain owing. A mortgage uses its home's id, and other debts use their
own id. From the budget's first year, non-bank targets are floors for waterfall
draws, capped registered withdrawals and capped dividends, so earlier spending
does not use the kept balances. RRIF minimum withdrawals still apply.

Review the winner’s base and downside budgets alongside `binding_constraint`,
`unspent_sources` and `debts_at_horizon` in the scenario diagnostics. Compare the
remaining balances with the ending targets and explain any excess or unpaid obligations.
The debt diagnostic reports balances at the horizon. Check the ending settlement
requirements and allowances before interpreting a balance as unpaid.
