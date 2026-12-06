# Inherited U.S. compatibility

The U.S. simulation path and its tutorials and research tools are retained from Life Model.
They use U.S. households and financial rules. For Ontario scenarios, start with the
[Ontario quickstart](ontario-quickstart.md).

## U.S. walkthroughs

- [Modeling a U.S. household](modeling-a-household.md)
- [2020–2025 U.S. backtest](backtest-2020-2025.md)
- [Household modeling agent skill](agent-skills/model-household/SKILL.md)

The fork repository contains the [example notebook](https://github.com/RoLoTo/life-model-ca/blob/main/ExampleSimulation.ipynb),
[packaged example specs](https://github.com/RoLoTo/life-model-ca/tree/main/src/life_model/spec/examples),
and the [dashboard](https://github.com/RoLoTo/life-model-ca/tree/main/dashboard),
[reinforcement learning](https://github.com/RoLoTo/life-model-ca/tree/main/deepqlearning), and
[language-model adviser](https://github.com/RoLoTo/life-model-ca/tree/main/slm) setup guides.

## Dashboard
The interactive dashboard simulates a two-person household (John and Jane) and charts income, bank
and 401k balances, debt, spending, 401k contributions and match, and income vs. taxes, with a
results table and CSV download. Its controls include the following.
- Each person: include/exclude, age, retirement age, salary, bonus, spending, starting bank balance,
  401k (balance, contribution, employer match) and number of children
- Household: start and end year, state of residence, annual salary and spending increase, bank
  interest rate, an optional home (price, mortgage rate and term) and optional healthcare costs
- Economy. Packaged scenarios such as `high_inflation`, `deflation` or `stochastic` control inflation and returns.
  There is no separate inflation control.

## Reinforcement learning
The deep learning module includes:
- A registry of financial environments (`financial`, plus `basic`, `high_earner`, `low_earner`, `mid_career` households) with domain randomization and a stochastic economy
- 16 financial action types (contributions, withdrawals, spending, early retirement), flattened into 52 discrete actions with amount buckets
- Utility-based reward presets for different objectives
- DQN, REINFORCE and PPO, planner-grade heuristic baselines, a statistical evaluation protocol, and policy-analysis reports
- The simulation-grounded language-model adviser in the `slm/` directory, which uses the same environment as its data generator
