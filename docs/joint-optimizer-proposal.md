---
orphan: true
---

# Proposed joint household optimizer

Historical design proposal. See [Ontario optimization and replay](ontario-optimization.md) for the shipped workflow.

A user should be able to supply a native `HouseholdSpec`, vary several decisions together, and ask which verified plan best meets a stated objective. The first release targets sustainable retirement spending for a selected Ontario taxpayer. The existing simulator evaluates funding, taxes, and terminal obligations for each plan. The optimizer selects which plans to evaluate.

## Public interface

Propose `life-model optimize household.yaml --search search.yaml --out output-dir` and a Python entry point under `life_model.optimize`. Ship Optuna in an optional `life-model[optimize]` extra, loaded only for TPE. The grid path uses the same evaluation and verification contract.

Keep the search request separate from `HouseholdSpec`. The household describes a simulated plan. The request declares choices, an objective, scenarios, and search settings. The following is a fragment of the proposed request for a synthetic household with existing events named `closing` and `sale`.

```yaml
version: 1
objective:
  kind: sustainable_spending
  person: alex
  from_year: 2035
  index_pct: 2
  upper_bound: 180000
space:
  - id: transaction_dates
    choices:
      - id: spring
        set:
          events[sale].at.month: 4
          events[closing].at.month: 4
      - id: autumn
        set:
          events[sale].at.month: 10
          events[closing].at.month: 10
  - id: mortgage_term
    values: [20, 25, 30]
    path: events[closing].cash_funding.term_years
  - id: withdrawal_policy
    choices:
      - id: tax_free_first
        set:
          withdrawal_order: [bank, brokerage, tax_free, pretax]
      - id: registered_first
        set:
          withdrawal_order: [bank, brokerage, pretax, tax_free]
scenarios:
  base: {}
  higher_mortgage_rate:
    set:
      events[closing].cash_funding.rate_pct: 6
    minimum_spending: 42000
sampler: tpe
seed: 42
budget: 40
```

Spending and floors use annual CAD at the start of the budget. Callers may supply ending source targets, debt allowances, and any additional bank reserve explicitly. The private CLI retains its current real-dollar scoring and converts or supplies the objective in the same units throughout its run.

Use existing native spec validation and ID-addressed changes. A choice may set several fields together. Stable IDs identify objects regardless of list order. Search configuration should reject unknown paths and overlapping writes between choices from different axes. The compiler hook handles edits that require ordering or derived fields. Use the selected decisions in every downside. A downside can vary a declared assumption, such as the mortgage rate in the example. A downside that attempts to overwrite a selected decision should be rejected during configuration validation.

The Python interface also accepts caller-supplied proposal and evaluation hooks. A caller can declare conditional choices, anchor trials, and local neighbors, or compile a whole candidate when one decision affects derived spec fields. Other callers can use the native evaluator and specify simple choices in YAML. Worker processes use the same selected runtime, and parallel callables must be importable and serializable. Configuration errors and unsupported worker setups surface explicitly.

## Search and verification

- Use the native Ontario spending evaluator for coarse and exact evaluation. Share budget bracketing and terminal-reserve handling. Keep the spending search resolution explicit and replay verified budgets with strict conservation checks.
- Support finite grid search and seeded, batched multivariate TPE. Reuse the existing patterns for ordered evaluation, decision deduplication, and exact finalist checks. The same decisions can yield different results under different scenarios or resolutions. Cache keys must reflect both.
- Distinguish invalid candidates, dated funding gaps, and unexpected engine errors. Preserve the engine's gap amount and date, and surface unexpected failures. A candidate qualifies only if its base and each downside with a configured floor are feasible and every floor passes at exact resolution. Scenarios without a floor are informational. An empty qualifying set yields no winner.
- Report the chosen decisions, score units, base and downside results, binding constraint, unspent sources, and debts at the horizon. Report the evaluated scope. TPE yields the best verified plan found within the search budget. An exhaustive claim applies only to the fully evaluated configured discrete space.

## Private integration and replay

The public repository owns the native evaluator, search machinery, and synthetic example. The caller owns its facts, domain builders, scenario composition, eligible levers, anchors and polish rules, and interpretation of the results. The Personal Finances adapter continues to compile each candidate from its private source inputs and to enforce opening facts and locked decisions. Its CLI delegates search through the Python interface and continues to own price-tier orchestration, reporting, and archive layout.

Preserve both samplers, CLI defaults and output fields, deterministic proposal order for the same settings, and downside eligibility. Compare against the existing synthetic grid and TPE fixtures. Verify contender ordering, no-winner behavior, and exact replay of the winner. If public defaults differ from the current private defaults, the compatibility caller supplies its current settings explicitly.

Historical bundles keep their own replay path and pinned runtime. New bundles should record the actual engine source and revision, optimizer and dependency versions, original search request, starting inputs, scenario definitions, seed, worker and batch settings, and exact winner replay inputs. Store the budget and ending targets with enough information to reproduce terminal reserve funding and avoid applying the living budget twice. Keep private bundles local. Where reconstructing a specific search matters, preserve the ordered proposal and evaluation trace.

## First implementation checkpoint

1. Validate the interface against one synthetic example whose transaction timing, financing, and withdrawal policy can all vary. Use both samplers and include a downside that disqualifies at least one otherwise feasible candidate.
2. Add a compatibility caller in Personal Finances after the public path works. Run both paths on the existing synthetic fixtures before making the new path the default.
3. Review the fixture results and archive compatibility before repinning the private CLI to the public implementation.

Native requests and the Python adapter use `life_model.search_pipeline` for
ordered grid exploration, refinement budgets, TPE phases and polish, screening
downsides, and exact finalist selection. The adapter supplies its proposal
and compiler functions, scenario evaluator, baseline decisions, and rules for
choosing distinct leaders and local variants. It writes the existing replay
bundle with the verified decisions.

The main review decision is whether the first public release needs general conditional choices in YAML. The proposed starting point is finite choices, linked patches, and named downside assumptions in YAML, with conditional rules and derived-field compilers supported through Python. The initial objective is Ontario sustainable spending. Additional objectives can use the same search machinery once their evaluation contracts are defined.
