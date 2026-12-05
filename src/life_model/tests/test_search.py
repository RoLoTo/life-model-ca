"""Search control flow is independent of the household and its reporting."""

import unittest
from concurrent.futures import ProcessPoolExecutor
from operator import neg

from life_model.search import evaluate_grid, evaluate_ordered, grid_indices, passes_floors, run_tpe_trials, sample_grid

try:
    import optuna
except ImportError:
    optuna = None


class TestSearch(unittest.TestCase):
    def test_grid_compiles_and_scores_in_decision_order(self):
        indices = list(grid_indices((2, 3)))
        self.assertEqual(indices, [(0, 0), (0, 1), (0, 2), (1, 0), (1, 1), (1, 2)])
        sample = sample_grid((2, 3), count=4, seed=7)
        self.assertEqual(sample, [(0, 2), (1, 1), (0, 0), (0, 1)])
        with ProcessPoolExecutor(max_workers=2) as pool:
            results = evaluate_grid(
                sample,
                lambda item: item[0] * 10 + item[1],
                lambda tasks: evaluate_ordered(neg, tasks, executor=pool),
            )
        self.assertEqual(results, [((0, 2), 2, -2), ((1, 1), 11, -11), ((0, 0), 0, 0), ((0, 1), 1, -1)])

    def test_only_required_scenarios_must_have_feasible_scores(self):
        floors = {"rates": 50.0, "income": 60.0}
        self.assertTrue(passes_floors({"rates": 50, "income": 61, "informational": None}, floors))
        self.assertFalse(passes_floors({"rates": 50, "income": 59}, floors))
        self.assertFalse(passes_floors({"rates": 50, "income": None}, floors))
        self.assertFalse(passes_floors({"rates": 50}, floors))
        self.assertTrue(passes_floors({}, {}))

    @unittest.skipIf(optuna is None, "Optuna extra not installed")
    def test_batched_tpe_reuses_completed_scores_and_prunes_inflight_duplicates(self):
        study = optuna.create_study(sampler=optuna.samplers.TPESampler(seed=5), direction="maximize")
        for number in [0, 0, 1, 0, 2]:
            study.enqueue_trial({"number": number})

        def suggest(trial):
            return trial.suggest_int("number", 0, 3)

        batches = []

        def evaluate(candidates):
            batches.append(candidates)
            return [candidate / 10 for candidate in candidates]

        evaluated = {}
        options = {
            "suggest": suggest,
            "key": int,
            "compile_candidate": lambda decision: 10 * decision,
            "evaluate_batch": evaluate,
            "score": float,
            "evaluated": evaluated,
            "batch_size": 2,
            "duplicate_limit": lambda want: 30,
        }
        self.assertEqual(run_tpe_trials(study, count=2, **options), [(0, 0, 0.0), (1, 10, 1.0)])
        self.assertEqual(run_tpe_trials(study, count=1, **options), [(2, 20, 2.0)])
        self.assertEqual(batches, [[0, 10], [20]])
        self.assertEqual([trial.value for trial in study.trials], [0.0, None, 1.0, 0.0, 2.0])
        self.assertEqual(study.trials[1].state, optuna.trial.TrialState.PRUNED)
        self.assertEqual(list(evaluated), [0, 1, 2])

    @unittest.skipIf(optuna is None, "Optuna extra not installed")
    def test_tpe_exhaustion_flushes_a_partial_batch_and_stops(self):
        study = optuna.create_study(direction="maximize")
        options = {
            "suggest": lambda trial: trial.suggest_categorical("only", ["option"]),
            "key": str,
            "compile_candidate": str,
            "evaluate_batch": lambda candidates: [5.0 for _ in candidates],
            "score": float,
            "evaluated": {},
            "count": 3,
            "batch_size": 3,
            "duplicate_limit": lambda want: 2,
        }
        self.assertEqual(run_tpe_trials(study, **options), [("option", "option", 5.0)])
        states = [trial.state for trial in study.trials]
        self.assertEqual(states, [optuna.trial.TrialState.COMPLETE] + [optuna.trial.TrialState.PRUNED] * 2)
        with self.assertRaisesRegex(ValueError, "duplicate_limit"):
            run_tpe_trials(study, **{**options, "duplicate_limit": lambda want: 0})
        with self.assertRaisesRegex(ValueError, "attempt_limit"):
            run_tpe_trials(study, **options, attempt_limit=0)

    @unittest.skipIf(optuna is None, "Optuna extra not installed")
    def test_attempt_limit_flushes_pending_unique_proposals(self):
        study = optuna.create_study(direction="maximize")
        for number in range(4):
            study.enqueue_trial({"number": number})
        results = run_tpe_trials(
            study,
            suggest=lambda trial: trial.suggest_int("number", 0, 3),
            key=int,
            compile_candidate=int,
            evaluate_batch=lambda candidates: [float(candidate) for candidate in candidates],
            score=float,
            evaluated={},
            count=4,
            batch_size=2,
            attempt_limit=1,
        )
        self.assertEqual(results, [(0, 0, 0.0)])
        states = [trial.state for trial in study.trials]
        self.assertEqual(states, [optuna.trial.TrialState.COMPLETE] + [optuna.trial.TrialState.WAITING] * 3)
