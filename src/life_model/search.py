"""Ordered search over caller-defined decisions, candidates and evaluations.

Keep proposal generation and batch feedback on the calling process. Callers
supply scoring and can evaluate a batch serially or use an existing executor.
"""

from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping, MutableMapping, Sequence
from concurrent.futures import Executor
from itertools import combinations, product
from math import prod
from random import Random
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from optuna.study import Study
    from optuna.trial import Trial

type Indices = tuple[int, ...]
type Scored[D, C, E] = tuple[D, C, E]


def grid_indices(shape: Indices) -> Iterator[Indices]:
    """Walk the index vectors in a discrete product in catalog order."""
    if any(size < 0 for size in shape):
        raise ValueError("grid sizes must be nonnegative")
    return product(*(range(size) for size in shape))


def sample_grid(shape: Indices, *, count: int, seed: int) -> list[Indices]:
    """Draw a seeded stratified sample, then fill with unseen uniform choices."""
    if count < 0:
        raise ValueError("count must be nonnegative")
    points = grid_indices(shape)
    total = prod(shape)
    target = min(count, total)
    if target >= total:
        return list(points)
    rng = Random(seed)
    chosen: list[Indices] = []
    seen: set[Indices] = set()

    columns = []
    for size in shape:
        column = list(range(size))
        rng.shuffle(column)
        columns.append(column)
    for index in range(min(max(shape), target)):
        vector = tuple(column[index % len(column)] for column in columns)
        if vector not in seen:
            seen.add(vector)
            chosen.append(vector)

    for _ in range(max(200, target * 20)):
        if len(chosen) >= target:
            break
        vector = tuple(rng.randrange(size) for size in shape)
        if vector not in seen:
            seen.add(vector)
            chosen.append(vector)
    return chosen


def grid_neighbors(
    shape: Indices,
    indices: Indices,
    *,
    radius: int = 1,
    include_pairwise: bool = True,
    all_values: Sequence[bool] | None = None,
) -> Iterator[Indices]:
    """Propose adjacent single-axis choices, followed by paired changes in axis order."""
    complete = all_values if all_values is not None else (False,) * len(shape)
    alternatives = []
    for axis, (size, current, use_all) in enumerate(zip(shape, indices, complete, strict=True)):
        available = range(size) if use_all else range(max(0, current - radius), min(size, current + radius + 1))
        choices = [value for value in available if value != current]
        alternatives.append(choices)
        for value in choices:
            yield indices[:axis] + (value,) + indices[axis + 1 :]
    if include_pairwise:
        for first, second in combinations(range(len(shape)), 2):
            for left, right in product(alternatives[first], alternatives[second]):
                yield indices[:first] + (left,) + indices[first + 1 : second] + (right,) + indices[second + 1 :]


def evaluate_ordered[T, E](
    evaluate: Callable[[T], E], tasks: Sequence[T], *, executor: Executor | None = None
) -> list[E]:
    """Return evaluations in task order, running singleton tasks on the caller."""
    if executor is None or len(tasks) <= 1:
        return [evaluate(task) for task in tasks]
    return list(executor.map(evaluate, tasks))


def evaluate_grid[D, C, E](
    points: Iterable[D],
    compile_candidate: Callable[[D], C],
    evaluate_batch: Callable[[list[C]], list[E]],
) -> list[Scored[D, C, E]]:
    """Compile and score an ordered grid batch, retaining the proposed points."""
    decisions = list(points)
    if not decisions:
        return []
    candidates = [compile_candidate(decision) for decision in decisions]
    return list(zip(decisions, candidates, evaluate_batch(candidates), strict=True))


def passes_floors(scores: Mapping[str, float | None], floors: Mapping[str, float]) -> bool:
    """Require a feasible score at or above every configured scenario floor."""
    return all((score := scores.get(name)) is not None and score >= floor for name, floor in floors.items())


def run_tpe_trials[K: Hashable, D, C, E](
    study: "Study",
    *,
    suggest: Callable[["Trial"], D],
    key: Callable[[D], K],
    compile_candidate: Callable[[D], C],
    evaluate_batch: Callable[[list[C]], list[E]],
    score: Callable[[E], float],
    evaluated: MutableMapping[K, Scored[D, C, E]],
    count: int,
    batch_size: int,
    duplicate_limit: Callable[[int], int] | None = None,
    attempt_limit: int | None = None,
) -> list[Scored[D, C, E]]:
    """Ask for up to count new decisions and tell their scores in ask order.

    Duplicate decisions reuse completed scores. A duplicate within the current
    batch is pruned because its score has yet to be computed. A caller may
    carry the study and cache across phases with different batch sizes.
    The attempt limit counts every proposal, including duplicates.
    """
    from optuna.trial import TrialState

    if count < 0:
        raise ValueError("count must be nonnegative")
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    if attempt_limit is not None and attempt_limit < 1:
        raise ValueError("attempt_limit must be positive")
    if duplicate_limit is None and attempt_limit is None:
        raise ValueError("Supply a duplicate or attempt limit to stop in an exhausted search space")

    results: list[Scored[D, C, E]] = []
    attempts = 0
    stalled = False
    while len(results) < count and not stalled:
        want = min(batch_size, count - len(results))
        max_duplicates = duplicate_limit(want) if duplicate_limit is not None else None
        if max_duplicates is not None and max_duplicates < 1:
            raise ValueError("duplicate_limit must return a positive limit")
        pending: list[tuple[Trial, K, D, C]] = []
        batch_keys: set[K] = set()
        duplicate_streak = 0
        while len(pending) < want:
            if attempt_limit is not None and attempts >= attempt_limit:
                stalled = True
                break
            trial = study.ask()
            decision = suggest(trial)
            decision_key = key(decision)
            attempts += 1
            if decision_key in evaluated or decision_key in batch_keys:
                duplicate_streak += 1
                if decision_key in evaluated:
                    study.tell(trial, score(evaluated[decision_key][2]))
                else:
                    study.tell(trial, state=TrialState.PRUNED)
                if max_duplicates is not None and duplicate_streak >= max_duplicates:
                    stalled = True
                    break
                continue
            duplicate_streak = 0
            batch_keys.add(decision_key)
            pending.append((trial, decision_key, decision, compile_candidate(decision)))

        if pending:
            evaluations = evaluate_batch([candidate for _, _, _, candidate in pending])
            for (trial, decision_key, decision, candidate), evaluation in zip(pending, evaluations, strict=True):
                item = (decision, candidate, evaluation)
                evaluated[decision_key] = item
                results.append(item)
                study.tell(trial, score(evaluation))
    return results
