"""Synthetic scoring tests for staged joint search."""

import unittest

from life_model.search_pipeline import ScenarioEvaluator, SearchPipeline


class TestSearchPipeline(unittest.TestCase):
    def test_coarse_floor_is_rechecked_and_backfilled_in_exact_order(self):
        calls = []
        base = {"a": 110, "b": 100, "c": 90}
        coarse = {"a": 50, "b": 50, "c": 20}
        exact = {"a": 49, "b": 50, "c": 49}

        def evaluate(requests):
            calls.append([(r.candidate, r.scenario_name, r.resolution, r.full_report) for r in requests])
            return [
                base[r.candidate]
                if r.scenario_name == "base"
                else (exact if r.resolution == 1 else coarse)[r.candidate]
                for r in requests
            ]

        evaluator = ScenarioEvaluator(evaluate, str, ("down",), {"down": 50})
        search = SearchPipeline(str, str, evaluator, score=float, status=lambda row: "feasible")
        search.grid(
            budget=3,
            resolution=10,
            exhaustive=False,
            catalog=lambda count: iter(("a", "b", "c")[:count]),
            initial_fraction=1,
        )
        finalists = search.verify(count=1, resolution=10, select_distinct=lambda rows, n: rows[:n], near_leader_cap=1)
        self.assertEqual([item.sample[1] for item in finalists.verified], ["b", "a"])
        self.assertEqual(finalists.winner.sample[1], "b")
        self.assertEqual(len(evaluator.checked_ids), 3)
        self.assertEqual(search.stages[-1].feasible, 1)
        self.assertEqual(calls[0], [("a", "base", 10, False), ("b", "base", 10, False), ("c", "base", 10, False)])

    def test_grid_refines_within_budget_in_proposal_order(self):
        evaluator = ScenarioEvaluator(
            lambda requests: [r.candidate for r in requests],
            int,
            (),
            {},
        )
        search = SearchPipeline(int, int, evaluator, score=float, status=lambda row: "feasible")
        search.grid(
            budget=5,
            resolution=4,
            exhaustive=False,
            catalog=lambda count: iter([1, 2, 3][:count]),
            neighbors=lambda decision: [2, decision + 1, decision + 2],
            select_seeds=lambda rows: sorted(rows, key=lambda item: -item[2])[:1],
        )
        self.assertEqual(list(search.evaluated), [1, 2, 3, 4, 5])
        self.assertEqual(
            [(s.stage, s.evaluated) for s in search.stages],
            [
                ("stage1_global_sample", 3),
                ("stage2_refine_round_1", 2),
            ],
        )

    def test_exact_reuse_checks_the_resolution_of_the_original_score(self):
        calls = []

        def evaluate(requests):
            calls.extend((work.candidate, work.resolution, work.full_report) for work in requests)
            return [100 if work.resolution > 1 else work.candidate for work in requests]

        evaluator = ScenarioEvaluator(evaluate, int, (), {})
        search = SearchPipeline(int, int, evaluator, score=float, status=lambda row: "feasible")
        search.grid(budget=2, resolution=10, exhaustive=False, catalog=lambda count: (1, 2), initial_fraction=1)
        selection = search.verify(
            count=None,
            resolution=1,
            select_distinct=lambda rows, count: rows[:count],
            reuse_exact_base=True,
        )
        self.assertEqual(selection.winner.base, 2)
        self.assertEqual(calls, [(1, 10, False), (2, 10, False), (1, 1, False), (2, 1, False)])

    def test_full_report_is_evaluated_even_when_the_initial_score_is_exact(self):
        calls = []

        def evaluate(requests):
            calls.extend(work.full_report for work in requests)
            return [1 for work in requests]

        evaluator = ScenarioEvaluator(evaluate, int, (), {})
        search = SearchPipeline(int, int, evaluator, score=float, status=lambda row: "feasible")
        search.grid(budget=1, resolution=1, exhaustive=True, catalog=lambda count: (1,))
        search.verify(
            count=None,
            resolution=1,
            select_distinct=lambda rows, count: rows[:count],
            reuse_exact_base=True,
            full_report=True,
        )
        self.assertEqual(calls, [False, True])
