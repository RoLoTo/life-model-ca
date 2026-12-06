"""Joint search over configured choices for a native Ontario household."""

import json
from concurrent.futures import ProcessPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from math import log1p, prod
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from . import api
from .canada.retirement import EndingTargets, SpendingGap, evaluate_spending, search_spending
from .search import evaluate_ordered, grid_indices, grid_neighbors, sample_grid
from .search_pipeline import EvaluationRequest, ScenarioEvaluator, SearchPipeline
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
    resolution_cad: int = Field(default=1, gt=0)
    workers: int = Field(default=1, gt=0)
    finalists: int | None = Field(default=None, gt=0)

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


def _score(spec: HouseholdSpec, objective: _Objective, seed: int, resolution: int) -> dict:
    search = search_spending(
        spec,
        person=objective.person,
        from_year=objective.from_year,
        index_pct=objective.index_pct,
        upper_bound=objective.upper_bound,
        cash_reserve=objective.cash_reserve,
        ending=objective.ending,
        seed=seed,
        resolution_cad=resolution,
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


@dataclass(frozen=True)
class _Candidate:
    indices: tuple[int, ...]
    decisions: dict[str, Any]
    changes: dict[str, Any]


@dataclass(frozen=True)
class _EvaluateScenario:
    spec: HouseholdSpec
    request: SearchRequest

    def __call__(self, work: EvaluationRequest[_Candidate]) -> dict:
        scenario = self.request.scenarios[work.scenario_name]
        stress = scenario.changes if work.scenario_name != "base" else {}
        try:
            candidate = api.apply_change(self.spec, sets=[*work.candidate.changes.items(), *stress.items()])
            return _score(candidate, self.request.objective, self.request.seed, work.resolution)
        except SpecValidationError as error:
            return {"status": "invalid", "reason": str(error)}


def _tpe_score(base: dict) -> float:
    score = base.get("annual_spending")
    if score is not None:
        return score
    if base["status"] == "infeasible":
        return -1 - log1p(max(0, base["gap"]["amount"]))
    return -1_000_000


def _feasible_score(evaluation: dict) -> int | None:
    return evaluation.get("annual_spending") if evaluation["status"] == "feasible" else None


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
    floors = {
        name: scenario.minimum_spending
        for name, scenario in request.scenarios.items()
        if scenario.minimum_spending is not None
    }

    def compile_candidate(indices: tuple[int, ...]) -> _Candidate:
        selected = [axis_options[index] for axis_options, index in zip(options, indices, strict=True)]
        decisions = {axis.id: option[0] for axis, option in zip(request.space, selected, strict=True)}
        changes = {path: value for _, edits in selected for path, value in edits.items()}
        return _Candidate(indices, decisions, changes)

    def select_leaders(rows, count):
        return sorted(rows, key=lambda row: -(_feasible_score(row[2]) or 0))[:count]

    disjoint_scenarios = tuple(name for name in request.scenarios if name != "base")
    evaluate = _EvaluateScenario(household, request)
    pool_context = ProcessPoolExecutor(max_workers=request.workers) if request.workers > 1 else nullcontext()
    with pool_context as executor:
        evaluator = ScenarioEvaluator(
            lambda tasks: evaluate_ordered(evaluate, tasks, executor=executor),
            lambda candidate: candidate.indices,
            disjoint_scenarios,
            floors,
            cache_downsides=True,
            combine_exact=True,
        )
        pipeline = SearchPipeline(
            tuple, compile_candidate, evaluator, score=_feasible_score, status=lambda evaluation: evaluation["status"]
        )

        exhaustive_grid = request.sampler == "grid" and limit == total
        resolution = 1 if exhaustive_grid else request.resolution_cad
        if request.sampler == "grid":
            if resolution > 1:
                categorical = tuple(
                    axis.choices is not None and size <= 4 for axis, size in zip(request.space, shape, strict=True)
                )
                pipeline.grid(
                    budget=limit,
                    resolution=resolution,
                    exhaustive=False,
                    catalog=lambda count: sample_grid(shape, count=count, seed=request.seed),
                    neighbors=lambda indices: grid_neighbors(shape, indices, all_values=categorical),
                    select_seeds=lambda rows: select_leaders(rows, 3),
                )
            else:
                pipeline.grid(
                    budget=limit,
                    resolution=resolution,
                    exhaustive=exhaustive_grid,
                    catalog=lambda count: grid_indices(shape),
                    initial_fraction=1,
                )
        else:
            try:
                import optuna
            except ImportError as error:
                raise api.InputError("TPE requires the optional life-model[optimize] extra") from error

            study = optuna.create_study(
                direction="maximize",
                sampler=optuna.samplers.TPESampler(seed=request.seed, multivariate=True),
            )
            ranges = [list(range(size)) for size in shape]

            def suggest(trial):
                return tuple(
                    trial.suggest_categorical(axis.id, values)
                    for axis, values in zip(request.space, ranges, strict=True)
                )

            pipeline.tpe(
                study,
                suggest=suggest,
                feedback=_tpe_score,
                phases=[("stage1_tpe", limit, request.workers)],
                resolution=resolution,
                attempt_limit=limit * 20,
            )

        selection = pipeline.verify(
            count=request.finalists,
            resolution=resolution,
            select_distinct=select_leaders,
            reuse_exact_base=resolution == 1,
        )

    exact = {item.sample[0]: item for item in selection.verified}
    results_by_indices = {}
    for indices, (_, candidate, coarse) in pipeline.evaluated.items():
        item = exact.get(indices)
        if item is None:
            scenarios = {"base": coarse}
            qualifies = None
        else:
            scenarios = {"base": item.base, **item.downsides}
            scenarios = {name: scenarios[name] for name in request.scenarios}
            qualifies = item.passes_floor and _feasible_score(item.base) is not None
        results_by_indices[indices] = {"decisions": candidate.decisions, "scenarios": scenarios, "qualifies": qualifies}

    candidates = list(results_by_indices.values())
    winner = results_by_indices[selection.winner.sample[0]] if selection.winner is not None else None
    winning_changes = selection.winner.sample[1].changes if selection.winner is not None else None
    complete = len(exact) == total

    winner_spec = None
    if winner is not None:
        assert winning_changes is not None
        base_spec = api.apply_change(household, sets=winning_changes.items())
        winner_spec = to_data(base_spec)
        _verify_winner(base_spec, request, winner)

    return {
        "sampler": request.sampler,
        "seed": request.seed,
        "scoring_units": f"CAD {objective.from_year}/year",
        "space_size": total,
        "evaluated_count": len(candidates),
        "complete": complete,
        **({"verified_count": len(exact)} if request.finalists is not None else {}),
        "optimality": (
            "no_qualifying_plan_found"
            if winner is None
            else "best_in_configured_space"
            if complete
            else "best_verified_plan_found"
        ),
        "winner": winner,
        "winner_spec": winner_spec,
        "candidates": candidates,
    }


def _verify_winner(base_spec: HouseholdSpec, request: SearchRequest, winner: dict) -> None:
    objective = request.objective
    for name, scenario in request.scenarios.items():
        if name != "base" and scenario.minimum_spending is None:
            continue
        spec = base_spec if name == "base" else api.apply_change(base_spec, sets=scenario.changes.items())
        trial = evaluate_spending(
            spec,
            person=objective.person,
            from_year=objective.from_year,
            annual_spending=winner["scenarios"][name]["annual_spending"],
            index_pct=objective.index_pct,
            cash_reserve=objective.cash_reserve,
            ending=objective.ending,
            seed=request.seed,
            check_conservation=True,
        )
        if trial.gap is not None:
            raise RuntimeError(f"Winner failed exact budget replay in {name!r}: {trial.gap}")


def replay(root: Path, output: Path, mode: str) -> None:
    """Compare a bundled native search or verify only its recorded winning plan."""
    from .replay_bundle import write_json

    request = load_request(root / "search-request.json")
    expected = json.loads((root / "search-result.json").read_text(encoding="utf-8"))
    if mode == "search":
        result = optimize(root / "starting-spec.json", request)
        reference = {key: value for key, value in expected.items() if key not in {"search_request", "engine_version"}}
        if result != reference:
            raise ValueError("Search results differ from the archive")
        result.update({key: expected[key] for key in ("search_request", "engine_version")})
        filename = "search-result.json"
    else:
        winner = expected["winner"]
        if winner is None:
            raise ValueError("The archive has no winner. Use --mode search to reproduce that outcome.")
        winner_spec = api.load_spec(expected["winner_spec"])
        scenarios = {"base": _score(winner_spec, request.objective, request.seed, 1)}
        for name, scenario in request.scenarios.items():
            if name == "base":
                continue
            try:
                stressed = api.apply_change(winner_spec, sets=scenario.changes.items())
                scenarios[name] = _score(stressed, request.objective, request.seed, 1)
            except SpecValidationError as error:
                scenarios[name] = {"status": "invalid", "reason": str(error)}
        if scenarios != winner["scenarios"]:
            raise ValueError("The winner's exact scenario scores differ from the archive")
        _verify_winner(winner_spec, request, winner)
        result = {"winner": winner, "winner_spec": expected["winner_spec"]}
        filename = "winner-replay.json"
    output.mkdir(mode=0o700, parents=True)
    write_json(output / filename, result)
