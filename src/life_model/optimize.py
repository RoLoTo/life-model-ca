"""Joint search over configured choices for a native Ontario household."""

from collections.abc import Callable, Iterator
from itertools import product
from math import log1p, prod
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from . import api
from .canada.retirement import EndingTargets, SpendingGap, evaluate_spending, search_spending
from .spec import HouseholdSpec, SpecValidationError, to_data


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class _Choice(_Config):
    id: str = Field(min_length=1)
    changes: dict[str, Any] = Field(alias="set", min_length=1)


class _Axis(_Config):
    id: str = Field(min_length=1)
    path: str | None = None
    values: list[str | int | float | bool | None] | None = Field(default=None, min_length=1)
    choices: list[_Choice] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def check_form(self):
        if self.choices is not None:
            if self.path is not None or self.values is not None:
                raise ValueError("Use choices or a path with values")
            if len({choice.id for choice in self.choices}) != len(self.choices):
                raise ValueError("Choice IDs must be unique within each axis")
        elif not self.path or self.values is None:
            raise ValueError("Supply choices or a path with values")
        elif len(set(self.values)) != len(self.values):
            raise ValueError("Axis values must be unique")
        return self

    def options(self) -> list[tuple[Any, dict[str, Any]]]:
        if self.choices is not None:
            return [(choice.id, choice.changes) for choice in self.choices]
        assert self.path is not None and self.values is not None
        return [(value, {self.path: value}) for value in self.values]


class _Objective(_Config):
    kind: Literal["sustainable_spending"]
    person: str = Field(min_length=1)
    from_year: int
    index_pct: float = Field(default=0, ge=0)
    upper_bound: int = Field(gt=0)
    cash_reserve: float = Field(default=0, ge=0)
    ending: EndingTargets = Field(default_factory=EndingTargets)


class _Scenario(_Config):
    changes: dict[str, Any] = Field(default_factory=dict, alias="set")
    minimum_spending: float | None = Field(default=None, ge=0)


class SearchRequest(_Config):
    """Reusable declaration of the choices, scenarios and objective for a search."""

    version: Literal[1]
    objective: _Objective
    space: list[_Axis] = Field(min_length=1)
    scenarios: dict[str, _Scenario] = Field(default_factory=lambda: {"base": _Scenario()})
    sampler: Literal["grid", "tpe"] = "grid"
    seed: int = Field(default=42, ge=0, lt=2**32)
    budget: int = Field(default=40, gt=0)

    @model_validator(mode="after")
    def check_space(self):
        if len({axis.id for axis in self.space}) != len(self.space):
            raise ValueError("Search axis IDs must be unique")
        if "base" not in self.scenarios or self.scenarios["base"].minimum_spending is not None:
            raise ValueError("Supply a base scenario without a downside minimum")
        return self


def load_request(path: str | Path) -> SearchRequest:
    """Load a search request from YAML or JSON."""
    try:
        return SearchRequest.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))
    except (yaml.YAMLError, ValidationError) as error:
        raise api.InputError(f"Invalid search request: {error}") from error


def _paths(data: dict, changes: dict) -> set[tuple[str, ...]]:
    """Resolve editable fields against a spec, addressing collection entries by ID."""
    paths = set()
    for path in changes:
        keys = tuple(key for key, _ in api._path_tokens(path))
        node = data
        for key in keys:
            if isinstance(node, list):
                if key.lstrip("-").isdigit():
                    raise api.InputError(f"{path}: use a nonnumeric collection ID")
                items = [item for item in node if isinstance(item, dict) and item.get("id") == key]
                if len(items) != 1:
                    raise api.InputError(f"{path}: expected one collection entry with ID {key!r}")
                node = items[0]
            elif isinstance(node, dict) and key in node:
                node = node[key]
            else:
                raise api.InputError(f"{path}: unknown household field {key!r}")
        if any(keys == prior[: len(keys)] or prior == keys[: len(prior)] for prior in paths):
            raise api.InputError(f"{path}: overlapping edits in the same patch")
        paths.add(keys)
    return paths


def _check_overlap(left: set[tuple], right: set[tuple], owner: str) -> None:
    for path in sorted(right):
        if any(path == prior[: len(path)] or prior == path[: len(prior)] for prior in left):
            raise api.InputError(f"{owner} overlaps a decision path at {'.'.join(path)}")


def _gap(gap: SpendingGap) -> dict:
    return {"kind": gap.kind, "when": gap.when, "amount": float(gap.amount)}


def _score(spec: HouseholdSpec, objective: _Objective, seed: int) -> dict:
    search = search_spending(
        spec,
        person=objective.person,
        from_year=objective.from_year,
        index_pct=objective.index_pct,
        upper_bound=objective.upper_bound,
        cash_reserve=objective.cash_reserve,
        ending=objective.ending,
        seed=seed,
    )
    if search.limited_by_upper_bound:
        raise api.InputError(f"Spending search reached upper_bound={objective.upper_bound}; choose a higher bound")
    trial = search.feasible
    assert search.next_infeasible is not None and search.next_infeasible.gap is not None
    binding = _gap(search.next_infeasible.gap)
    if trial is None:
        return {"status": "infeasible", "gap": binding}
    unspent = {}
    for source, balance in (trial.ending_sources or {}).items():
        excess = float(balance) - float(objective.ending.sources.get(source, 0))
        if source == "bank":
            excess -= float(trial.reserve_for_unpaid_tax or 0) + float(trial.ending_liabilities or 0)
            excess -= objective.cash_reserve
        if excess >= 1:
            unspent[source] = round(excess, 2)
    return {
        "status": "feasible",
        "annual_spending": int(trial.annual_spending),
        "binding_constraint": binding,
        "unspent_sources": unspent,
        "debts_at_horizon": {key: float(amount) for key, amount in (trial.ending_debts or {}).items()},
    }


def _evaluate(spec: HouseholdSpec, request: SearchRequest, decisions: dict) -> dict:
    scenarios = {}
    for name, scenario in request.scenarios.items():
        try:
            stress = scenario.changes if name != "base" else {}
            candidate = api.apply_change(spec, sets=[*decisions.items(), *stress.items()])
            scenarios[name] = _score(candidate, request.objective, request.seed)
        except SpecValidationError as error:
            scenarios[name] = {"status": "invalid", "reason": str(error)}
    return scenarios


def _proposals(
    request: SearchRequest, shape: tuple[int, ...]
) -> Iterator[tuple[tuple[int, ...], Callable[[float], None] | None]]:
    if request.sampler == "grid":
        for indices in product(*(range(size) for size in shape)):
            yield indices, None
        return

    try:
        import optuna
    except ImportError as error:
        raise api.InputError("TPE requires the optional life-model[optimize] extra") from error

    study = optuna.create_study(
        direction="maximize",
        sampler=optuna.samplers.TPESampler(seed=request.seed, multivariate=True),
    )
    ranges = [list(range(size)) for size in shape]
    while True:
        trial = study.ask()
        indices = tuple(
            trial.suggest_categorical(axis.id, values)
            for axis, values in zip(request.space, ranges, strict=True)
        )

        def tell(value: float) -> None:
            study.tell(trial, value)

        yield indices, tell


def optimize(spec: api.SpecLike, request: SearchRequest) -> dict:
    """Search joint decision vectors and rank results verified at whole-dollar resolution."""
    household = api.load_spec(spec)
    objective = request.objective
    if not any(person.id == objective.person for person in household.people):
        raise api.InputError(f"Unknown spending objective person {objective.person!r}")
    if not household.meta.ontario_settings_for(objective.person, sole_person=len(household.people) == 1):
        raise api.InputError("The spending objective requires an Ontario tax policy for the selected person")
    end_year = household.meta.end_year
    if end_year is None or not household.meta.start_year <= objective.from_year <= end_year:
        raise api.InputError("Supply a finite horizon containing the budget start year")

    data = household.model_dump(mode="json")
    options = [axis.options() for axis in request.space]
    decision_paths: set[tuple] = set()
    for axis, alternatives in zip(request.space, options, strict=True):
        paths = set().union(*(_paths(data, edits) for _, edits in alternatives))
        _check_overlap(decision_paths, paths, f"Axis {axis.id!r}")
        decision_paths.update(paths)
    for name, scenario in request.scenarios.items():
        paths = _paths(data, scenario.changes)
        if name != "base":
            _check_overlap(decision_paths, paths, f"Scenario {name!r}")

    household = api.apply_change(household, sets=request.scenarios["base"].changes.items())
    shape = tuple(len(axis_options) for axis_options in options)
    total = prod(shape)
    limit = min(total, request.budget)
    seen = {}
    candidates = []
    winner = None
    winner_spec = None
    for attempt, (indices, tell) in enumerate(_proposals(request, shape), start=1):
        if indices in seen:
            if tell is not None:
                tell(seen[indices])
            if attempt >= limit * 20:
                break
            continue

        selected = [axis_options[index] for axis_options, index in zip(options, indices, strict=True)]
        decisions = {axis.id: option[0] for axis, option in zip(request.space, selected, strict=True)}
        changes = {path: value for _, edits in selected for path, value in edits.items()}
        scenarios = _evaluate(household, request, changes)
        base = scenarios["base"]
        qualifies = base["status"] == "feasible" and all(
            scenario.minimum_spending is None
            or (
                scenarios[name]["status"] == "feasible"
                and scenarios[name]["annual_spending"] >= scenario.minimum_spending
            )
            for name, scenario in request.scenarios.items()
        )
        score = base.get("annual_spending")
        if score is not None:
            feedback = score
        elif base["status"] == "infeasible":
            feedback = -1 - log1p(max(0, base["gap"]["amount"]))
        else:
            feedback = -1_000_000
        seen[indices] = feedback
        if tell is not None:
            tell(feedback)
        result = {"decisions": decisions, "scenarios": scenarios, "qualifies": qualifies}
        candidates.append(result)
        if qualifies and (
            winner is None or base["annual_spending"] > winner["scenarios"]["base"]["annual_spending"]
        ):
            winner = result
            winner_spec = to_data(api.apply_change(household, sets=changes.items()))
        if len(seen) >= limit:
            break

    if winner is not None:
        replay = evaluate_spending(
            winner_spec,
            person=objective.person,
            from_year=objective.from_year,
            annual_spending=winner["scenarios"]["base"]["annual_spending"],
            index_pct=objective.index_pct,
            cash_reserve=objective.cash_reserve,
            ending=objective.ending,
            seed=request.seed,
            check_conservation=True,
        )
        if replay.gap is not None:
            raise RuntimeError(f"Winner failed exact budget replay: {replay.gap}")

    return {
        "sampler": request.sampler,
        "seed": request.seed,
        "scoring_units": f"CAD {objective.from_year}/year",
        "space_size": total,
        "evaluated_count": len(candidates),
        "complete": len(candidates) == total,
        "optimality": (
            "no_qualifying_plan_found" if winner is None
            else "best_in_configured_space" if len(candidates) == total
            else "best_verified_plan_found"
        ),
        "winner": winner,
        "winner_spec": winner_spec,
        "candidates": candidates,
    }
