"""Staged joint search over caller-defined plans and scenario evaluations."""

from collections.abc import Callable, Hashable, Iterable, Mapping
from dataclasses import dataclass
from itertools import chain, islice
from typing import TYPE_CHECKING, Any, Literal

from .search import Scored, evaluate_grid, passes_floors, run_tpe_trials

if TYPE_CHECKING:
    from optuna.study import Study
    from optuna.trial import Trial


@dataclass(frozen=True)
class EvaluationRequest[C]:
    candidate: C
    scenario_name: str
    resolution: int
    full_report: bool = False


@dataclass(frozen=True)
class Stage:
    stage: str
    evaluated: int
    feasible: int
    infeasible: int
    invalid: int
    best_before: float | None
    best_after: float | None
    improvement: float | None


@dataclass(frozen=True)
class Verified[D, C, E]:
    sample: Scored[D, C, E]
    base: E
    downsides: dict[str, E]
    passes_floor: bool


@dataclass(frozen=True)
class Finalists[D, C, E]:
    verified: list[Verified[D, C, E]]
    finalists: list[Verified[D, C, E]]
    winner: Verified[D, C, E] | None


class ScenarioEvaluator[C, E]:
    """Dispatch ordered base and downside requests using an optional per-case cache."""

    def __init__(
        self,
        evaluate: Callable[[list[EvaluationRequest[C]]], list[E]],
        identity: Callable[[C], Hashable],
        downside_names: tuple[str, ...],
        floors: Mapping[str, float],
        *,
        cache_downsides: bool = False,
        combine_exact: bool = False,
    ):
        self.evaluate = evaluate
        self.identity = identity
        self.downside_names = downside_names
        self.floors = dict(floors)
        self.combine_exact = combine_exact
        self.checked_ids: set[Hashable] = set()
        self._cache: dict[tuple[Hashable, int], dict[str, E]] | None = {} if cache_downsides else None

    def base(self, candidates: Iterable[C], resolution: int, full_report: bool = False) -> list[E]:
        return self.evaluate(
            [EvaluationRequest(candidate, "base", resolution, full_report) for candidate in candidates]
        )

    def _with_downsides(
        self,
        candidates: list[C],
        resolution: int,
        first: list[EvaluationRequest[C]],
    ) -> tuple[list[E], list[dict[str, E]]]:
        results: list[dict[str, E]] = []
        pending: list[tuple[int, Hashable, str, EvaluationRequest[C]]] = []
        for index, candidate in enumerate(candidates):
            ident = self.identity(candidate)
            cached = self._cache.get((ident, resolution)) if self._cache is not None else None
            results.append(dict(cached) if cached is not None else {})
            if cached is None and self.downside_names:
                self.checked_ids.add(ident)
                pending.extend(
                    (index, ident, name, EvaluationRequest(candidate, name, resolution)) for name in self.downside_names
                )
        values = self.evaluate(first + [request for _, _, _, request in pending]) if first or pending else []
        by_id: dict[Hashable, dict[str, E]] = {}
        for (index, ident, name, _), value in zip(pending, values[len(first) :], strict=True):
            results[index][name] = value
            by_id.setdefault(ident, {})[name] = value
        if self._cache is not None:
            self._cache.update({(ident, resolution): outcomes for ident, outcomes in by_id.items()})
        return values[: len(first)], results

    def downsides(self, candidates: list[C], resolution: int) -> list[dict[str, E]]:
        return self._with_downsides(candidates, resolution, [])[1]

    def exact(self, candidates: list[C], *, full_report: bool) -> tuple[list[E], list[dict[str, E]]]:
        if self.combine_exact:
            tasks = [EvaluationRequest(candidate, "base", 1, full_report) for candidate in candidates]
            return self._with_downsides(candidates, 1, tasks)
        return self.base(candidates, 1, full_report), self.downsides(candidates, 1)


class SearchPipeline[K: Hashable, D, C, E]:
    """Track proposal phases and verify finalists with caller-supplied scoring and policy hooks."""

    def __init__(
        self,
        key: Callable[[D], K],
        compile_candidate: Callable[[D], C],
        evaluator: ScenarioEvaluator[C, E],
        *,
        score: Callable[[E], float | None],
        status: Callable[[E], Literal["feasible", "infeasible", "invalid"]],
        initial: Mapping[K, Scored[D, C, E]] | None = None,
    ):
        self.key = key
        self.compile_candidate = compile_candidate
        self.evaluator = evaluator
        self.score = score
        self.status = status
        self.evaluated: dict[K, Scored[D, C, E]] = dict(initial or {})
        self.stages: list[Stage] = []
        self._initial = frozenset(self.evaluated)
        self._exact_base_keys: set[K] = set()

    @property
    def proposed_count(self) -> int:
        return len(self.evaluated) - len(self._initial)

    def _best(self) -> float | None:
        return max(
            (value for _, _, ev in self.evaluated.values() if (value := self.score(ev)) is not None), default=None
        )

    def _ordered(self, rows: Iterable[Scored[D, C, E]]) -> list[Scored[D, C, E]]:
        return sorted(rows, key=lambda row: -(self.score(row[2]) or -1.0))

    def _counts(
        self, name: str, rows: list[Scored[D, C, E]], before: float | None, after: float | None
    ) -> float | None:
        statuses = [self.status(ev) for _, _, ev in rows]
        improvement = after - before if after is not None and before is not None else None
        self.stages.append(
            Stage(
                name,
                len(rows),
                statuses.count("feasible"),
                statuses.count("infeasible"),
                statuses.count("invalid"),
                before,
                after,
                improvement,
            )
        )
        return improvement

    def _fresh(self, points: Iterable[D], count: int) -> Iterable[D]:
        if count <= 0:
            return
        seen = set(self.evaluated)
        for point in points:
            key = self.key(point)
            if key not in seen:
                seen.add(key)
                count -= 1
                yield point
                if count == 0:
                    return

    def _evaluate(self, points: Iterable[D], resolution: int) -> list[Scored[D, C, E]]:
        rows = evaluate_grid(
            points, self.compile_candidate, lambda candidates: self.evaluator.base(candidates, resolution)
        )
        evaluated = {self.key(row[0]): row for row in rows}
        self.evaluated.update(evaluated)
        self._remember_resolution(evaluated, resolution)
        return rows

    def _remember_resolution(self, keys: Iterable[K], resolution: int) -> None:
        if resolution == 1:
            self._exact_base_keys.update(keys)
        else:
            self._exact_base_keys.difference_update(keys)

    def grid(
        self,
        *,
        budget: int,
        resolution: int,
        exhaustive: bool,
        catalog: Callable[[int], Iterable[D]],
        initial_fraction: float = 0.6,
        neighbors: Callable[[D], Iterable[D]] | None = None,
        select_seeds: Callable[[list[Scored[D, C, E]]], list[Scored[D, C, E]]] | None = None,
    ) -> None:
        """Score the ordered grid or refine a bounded sample around caller-selected leaders."""
        initial = budget if exhaustive else max(1, round(budget * initial_fraction))
        before = self._best()
        rows = self._evaluate(islice(catalog(initial), initial), 1 if exhaustive else resolution)
        self._counts("exhaustive" if exhaustive else "stage1_global_sample", rows, before, self._best())
        if exhaustive or neighbors is None or select_seeds is None:
            return

        round_number = 0
        while self.proposed_count < budget:
            pool = [
                row
                for key, row in self.evaluated.items()
                if key not in self._initial and self.status(row[2]) == "feasible"
            ]
            leaders = select_seeds(pool)
            nearby = chain.from_iterable(neighbors(decision) for decision, _, _ in leaders)
            before = self._best()
            rows = self._evaluate(self._fresh(nearby, budget - self.proposed_count), resolution)
            if not rows:
                break
            round_number += 1
            improvement = self._counts(f"stage2_refine_round_{round_number}", rows, before, self._best())
            if improvement is not None and improvement <= 1e-6:
                break

    def tpe(
        self,
        study: "Study",
        *,
        suggest: Callable[["Trial"], D],
        feedback: Callable[[E], float],
        phases: Iterable[tuple[str, int, int]],
        resolution: int,
        anchors: Iterable[Mapping[str, Any]] = (),
        duplicate_limit: Callable[[int], int] | None = None,
        attempt_limit: int | None = None,
    ) -> None:
        """Run ordered Optuna phases with absolute evaluation targets and distinct batch sizes."""
        phases = tuple(phases)
        if phases:
            for anchor in islice(anchors, phases[-1][1]):
                study.enqueue_trial(dict(anchor))
        for name, target, batch_size in phases:
            before = self._best()
            rows = run_tpe_trials(
                study,
                suggest=suggest,
                key=self.key,
                compile_candidate=self.compile_candidate,
                evaluate_batch=lambda candidates: self.evaluator.base(candidates, resolution),
                score=feedback,
                evaluated=self.evaluated,
                count=max(0, target - self.proposed_count),
                batch_size=batch_size,
                duplicate_limit=duplicate_limit,
                attempt_limit=attempt_limit,
            )
            if rows:
                self._remember_resolution((self.key(row[0]) for row in rows), resolution)
                self._counts(name, rows, before, self._best())

    def _clears(self, outcomes: Mapping[str, E], *, margin: float = 0) -> bool:
        floors = self.evaluator.floors
        if margin:
            floors = {name: floor - margin for name, floor in floors.items()}
        return passes_floors({name: self.score(ev) for name, ev in outcomes.items()}, floors)

    def _eligible(self, rows: list[Scored[D, C, E]], resolution: int) -> list[Scored[D, C, E]]:
        if not self.evaluator.floors:
            return rows
        outcomes = self.evaluator.downsides([candidate for _, candidate, _ in rows], resolution)
        return [row for row, values in zip(rows, outcomes, strict=True) if self._clears(values)]

    def polish(
        self,
        choose_variants: Callable[[Callable[[], D], Callable[[Iterable[D]], bool], Callable[[], bool]], None],
        *,
        budget: int,
        resolution: int,
        probe_count: int,
    ) -> None:
        """Spend a separate local-refinement budget, retaining only improving eligible leaders."""
        if budget <= 0:
            return
        pool = self._ordered(
            row for key, row in self.evaluated.items() if key not in self._initial and self.score(row[2]) is not None
        )
        eligible = self._eligible(pool[:probe_count], resolution)
        if not eligible:
            return
        leader = eligible[0]
        before = self.score(leader[2])
        evaluated: list[Scored[D, C, E]] = []

        def try_variants(points: Iterable[D]) -> bool:
            nonlocal leader
            rows = self._evaluate(self._fresh(points, budget - len(evaluated)), resolution)
            evaluated.extend(rows)
            previous = self.score(leader[2])
            assert previous is not None
            improving = self._ordered(
                row for row in rows if (value := self.score(row[2])) is not None and value > previous + 1e-6
            )
            eligible = self._eligible(improving, resolution)
            if eligible:
                leader = eligible[0]
            return bool(eligible)

        choose_variants(lambda: leader[0], try_variants, lambda: len(evaluated) < budget)
        if evaluated:
            self._counts("stage2_nearterm_polish", evaluated, before, self.score(leader[2]))

    def verify(
        self,
        *,
        count: int | None,
        resolution: int,
        select_distinct: Callable[[list[Scored[D, C, E]], int], list[Scored[D, C, E]]],
        near_leader_cap: int | None = None,
        screen_batch_size: int | None = None,
        full_report: bool = False,
        reuse_exact_base: bool = False,
        require_coarse_score: bool = False,
    ) -> Finalists[D, C, E]:
        """Screen downsides, replay the shortlist at exact resolution, and select the best qualifier."""
        before = self._best()
        verified: list[Verified[D, C, E]] = []

        def qualifying(item: Verified[D, C, E]) -> bool:
            return item.passes_floor and self.status(item.base) == "feasible"

        def check(rows: list[Scored[D, C, E]]) -> None:
            if rows:
                candidates = [candidate for _, candidate, _ in rows]
                if (
                    reuse_exact_base
                    and not full_report
                    and all(self.key(row[0]) in self._exact_base_keys for row in rows)
                ):
                    base = [ev for _, _, ev in rows]
                    downsides = self.evaluator.downsides(candidates, 1)
                else:
                    base, downsides = self.evaluator.exact(candidates, full_report=full_report)
                verified.extend(
                    Verified(row, exact, outcomes, self._clears(outcomes))
                    for row, exact, outcomes in zip(rows, base, downsides, strict=True)
                )

        if count is None:
            check(list(self.evaluated.values()))
        else:
            ratings = [
                row
                for row in self.evaluated.values()
                if self.status(row[2]) == "feasible" and (not require_coarse_score or self.score(row[2]) is not None)
            ]
            self._shortlist(
                ratings,
                count,
                resolution,
                select_distinct,
                near_leader_cap,
                screen_batch_size,
                check,
                lambda: any(map(qualifying, verified)),
                lambda: {self.evaluator.identity(item.sample[1]) for item in verified},
            )

        verified.sort(
            key=lambda item: (
                item.passes_floor,
                self.status(item.base) == "feasible",
                value if (value := self.score(item.base)) is not None else -1.0,
            ),
            reverse=True,
        )
        finalists = verified[:count]
        winners = [item for item in finalists if qualifying(item)]
        after = max((value for item in winners if (value := self.score(item.base)) is not None), default=None)
        feasible = sum(map(qualifying, verified))
        self.stages.append(
            Stage(
                "stage3_finalist_verification",
                len(verified),
                feasible,
                len(verified) - feasible,
                0,
                before,
                after,
                after - before if before is not None and after is not None else None,
            )
        )
        return Finalists(verified, finalists, winners[0] if winners else None)

    def _shortlist(
        self,
        ratings: list[Scored[D, C, E]],
        count: int,
        resolution: int,
        select_distinct: Callable[[list[Scored[D, C, E]], int], list[Scored[D, C, E]]],
        cap: int | None,
        wave_size: int | None,
        check: Callable[[list[Scored[D, C, E]]], None],
        has_winner: Callable[[], bool],
        checked: Callable[[], set[Hashable]],
    ) -> None:
        def identity(row: Scored[D, C, E]) -> Hashable:
            return self.evaluator.identity(row[1])

        def near_leaders(rows: list[Scored[D, C, E]]) -> list[Scored[D, C, E]]:
            best = max((score for row in rows if (score := self.score(row[2])) is not None), default=None)
            if resolution <= 1 or best is None:
                return []
            nearby = [
                row for row in rows if (score := self.score(row[2])) is not None and score >= best - resolution - 1e-9
            ]
            return select_distinct(nearby, cap) if cap is not None and len(nearby) > cap else self._ordered(nearby)

        def dedupe(*groups: list[Scored[D, C, E]]) -> list[Scored[D, C, E]]:
            ordered: dict[Hashable, Scored[D, C, E]] = {}
            for row in chain.from_iterable(groups):
                ordered.setdefault(identity(row), row)
            return list(ordered.values())

        if not self.evaluator.floors or not ratings:
            check(dedupe(near_leaders(ratings), select_distinct(ratings, count))[:cap])
            return

        ranked = self._ordered(ratings) if wave_size is not None else ratings
        step = wave_size or len(ranked)
        qualify: list[Scored[D, C, E]] = []
        near: list[Scored[D, C, E]] = []
        cursor = 0

        def screen(wave: list[Scored[D, C, E]]) -> Iterable[tuple[Scored[D, C, E], dict[str, E]]]:
            outcomes = self.evaluator.downsides([row[1] for row in wave], resolution)
            return zip(wave, outcomes, strict=True)

        while cursor < len(ranked):
            if wave_size is not None and count > 0 and len(qualify) >= count:
                distinct = select_distinct(qualify, count)
                if len(distinct) >= count:
                    kth_score = min(self.score(row[2]) or -1.0 for row in distinct)
                    next_score = self.score(ranked[cursor][2]) or -1.0
                    if next_score < kth_score - resolution - 1e-6:
                        break
                    if cap is not None and len(qualify) >= cap and cursor >= max(cap * 2, count * 3):
                        break
            wave = ranked[cursor : cursor + step]
            cursor += len(wave)
            for row, values in screen(wave):
                if self._clears(values):
                    qualify.append(row)
                elif resolution > 1 and self._clears(values, margin=resolution * 2):
                    near.append(row)

        near_miss_count = min(count, 2) if qualify and wave_size is not None else count
        selected = dedupe(
            near_leaders(qualify), select_distinct(qualify, count), select_distinct(near, near_miss_count)
        )
        if cap is not None:
            selected = selected[: cap + near_miss_count]
        check(selected or select_distinct(ranked, count))
        seen = checked()
        remaining = self._ordered(row for row in qualify if identity(row) not in seen)
        batch = max(1, count)
        for offset in range(0, len(remaining), batch):
            if has_winner():
                return
            check(remaining[offset : offset + batch])
        while not has_winner() and cursor < len(ranked):
            wave = ranked[cursor : cursor + step]
            cursor += len(wave)
            seen = checked()
            tail = [row for row, values in screen(wave) if self._clears(values) and identity(row) not in seen]
            check(tail[:batch])
