"""Joint decisions and exact downside eligibility on a synthetic Ontario household."""

import json
from pathlib import Path

import pytest

from life_model import api
from life_model.optimize import SearchRequest, load_request, optimize

from .test_cli import invoke_json

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "canada"
HOUSEHOLD = EXAMPLES / "joint-optimizer-household.yaml"
REQUEST = EXAMPLES / "joint-optimizer-search.yaml"


def test_grid_verifies_the_same_decisions_under_the_downside(tmp_path):
    out = tmp_path / "run"
    code, result = invoke_json("optimize", str(HOUSEHOLD), "--search", str(REQUEST), "--out", str(out))
    assert code == 0, result
    search = result["search"]
    assert search["complete"]
    assert search["evaluated_count"] == search["space_size"] == 8
    assert search["winner"]["decisions"]["mortgage_term"] == 20
    assert search["winner"]["scenarios"]["higher_mortgage_rate"]["annual_spending"] >= 105990
    rejected = [
        candidate
        for candidate in search["candidates"]
        if candidate["decisions"]["transaction_dates"] == "spring" and candidate["decisions"]["mortgage_term"] == 25
    ]
    assert len(rejected) == 2
    assert all(candidate["scenarios"]["base"]["status"] == "feasible" for candidate in rejected)
    assert all(not candidate["qualifies"] for candidate in rejected)
    assert json.loads((out / "search-result.json").read_text()) == search


def test_seeded_tpe_proposes_distinct_candidates():
    pytest.importorskip("optuna")
    request = load_request(REQUEST).model_copy(update={"sampler": "tpe", "budget": 2})
    one = optimize(HOUSEHOLD, request)
    two = optimize(HOUSEHOLD, request)
    assert one == two
    assert one["evaluated_count"] == 2
    assert one["candidates"][0]["decisions"] != one["candidates"][1]["decisions"]
    assert not one["complete"]


def test_wrong_path_and_downside_that_replaces_decision_fail_before_scoring():
    request = load_request(REQUEST).model_dump(by_alias=True)
    request["space"][1]["path"] = "events[closing].cash_funding.no_such_field"
    with pytest.raises(api.InputError, match="unknown household field"):
        optimize(HOUSEHOLD, SearchRequest.model_validate(request))
    request["space"][1]["path"] = "events[closing].cash_funding.term_years"
    request["scenarios"]["higher_mortgage_rate"]["set"] = {"events.closing.cash_funding.term_years": 30}
    with pytest.raises(api.InputError, match="overlaps a decision path"):
        optimize(HOUSEHOLD, SearchRequest.model_validate(request))


def test_base_changes_precede_decisions_and_no_winner_is_valid():
    data = load_request(REQUEST).model_dump(by_alias=True)
    data["budget"] = 1
    data["scenarios"]["base"]["set"] = {"events[closing].cash_funding.term_years": 30}
    data["scenarios"]["higher_mortgage_rate"]["minimum_spending"] = 149000
    result = optimize(HOUSEHOLD, SearchRequest.model_validate(data))
    assert result["winner"] is None
    assert result["winner_spec"] is None
    candidate = result["candidates"][0]
    assert candidate["scenarios"]["base"]["annual_spending"] == 107334
    assert candidate["scenarios"]["higher_mortgage_rate"]["annual_spending"] < 149000


@pytest.mark.parametrize("sampler", ["grid", "tpe"])
def test_staged_request_runs_ordered_parallel_batches_and_verifies_reported_budget(sampler):
    if sampler == "tpe":
        pytest.importorskip("optuna")
    request = load_request(REQUEST).model_dump(by_alias=True)
    request.update(sampler=sampler, budget=6, resolution_cad=2000, workers=2, finalists=1)
    request["scenarios"]["higher_mortgage_rate"]["minimum_spending"] = 100000
    search = optimize(HOUSEHOLD, SearchRequest.model_validate(request))
    assert search["evaluated_count"] <= 6
    assert not search["complete"]
    assert search["verified_count"] == sum(candidate["qualifies"] is not None for candidate in search["candidates"])
    assert search["winner"]["qualifies"]
    assert search["winner"]["scenarios"]["higher_mortgage_rate"]["annual_spending"] >= 100000

    # The selected candidate has exactly the same report as a whole-dollar search.
    exact = optimize(HOUSEHOLD, load_request(REQUEST))
    replay = next(row for row in exact["candidates"] if row["decisions"] == search["winner"]["decisions"])
    assert search["winner"]["scenarios"] == replay["scenarios"]


def test_native_archive_replays_after_source_input_removal(tmp_path):
    import os
    import subprocess
    import sys

    spec = tmp_path / "household.yaml"
    spec.write_bytes(HOUSEHOLD.read_bytes())
    request_path = tmp_path / "request.json"
    request = load_request(REQUEST).model_copy(update={"workers": 2})
    request_path.write_text(request.model_dump_json(by_alias=True))
    archive = tmp_path / "archive"
    archive.mkdir()
    code, result = invoke_json("optimize", str(spec), "--search", str(request_path), "--out", str(archive))
    assert code == 0, result
    assert "winner" in result["search"]
    assert (archive.stat().st_mode & 0o777) == 0o700
    spec.unlink()
    request_path.unlink()

    environment = {**os.environ, "PYTHONPATH": str(tmp_path / "missing"), "LIFE_MODEL_CHECKOUT": "/unavailable"}
    for mode in ("search", "winner"):
        output = tmp_path / mode
        process = subprocess.run(
            [sys.executable, "-I", str(archive / "replay.py"), "--mode", mode, "--output", str(output)],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        assert process.returncode == 0, process.stderr
    assert (tmp_path / "search/search-result.json").read_bytes() == (archive / "search-result.json").read_bytes()
    winner = json.loads((tmp_path / "winner/winner-replay.json").read_text())
    assert winner["winner"] == result["search"]["winner"]

    checked = subprocess.run(
        [sys.executable, "-I", str(archive / "replay.py"), "--check"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert checked.returncode == 0, checked.stderr
