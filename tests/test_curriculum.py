"""T17 (#18): local block allocation, the local return table on the main learner, and the mock local -> full run."""

import copy
import gzip
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

TASKS = ("G1", "G2", "G3", "G4")


def settings(**updates: object) -> Any:
    from mc_diamond.curriculum import CurriculumConfig
    return CurriculumConfig.model_validate({"tasks": {task: f"{task}.yaml" for task in TASKS}, "full": "C4.yaml", **updates})


def test_first_blocks_cover_every_task_then_unsampled_then_failure_rate_with_ties_in_task_order() -> None:
    from mc_diamond.curriculum import next_task
    config = settings()
    counts = dict.fromkeys(TASKS, 0)
    for task in TASKS:  # the first 4,000: 1,000 each, G1 to G4
        assert next_task(counts, {}, 15000 - sum(counts.values()), config) == (task, "first")
        counts[task] += 1000
    even = {task: [True, False] for task in TASKS}
    assert next_task(counts, even, 11000, config) == ("G1", "failure_rate")  # a tie goes G1 -> G4
    assert next_task(counts, {**even, "G3": [False, False]}, 11000, config) == ("G3", "failure_rate")
    assert next_task(counts, {**even, "G3": [False, False], "G2": []}, 11000, config) == ("G2", "unsampled")
    # Only the latest 20 training episodes count: 30 old failures behind 20 successes are a failure rate of 0.
    recovered = {**even, "G1": [False] * 30 + [True] * 20, "G4": [False] * 19 + [True]}
    assert next_task(counts, recovered, 11000, config) == ("G4", "failure_rate")


def test_g4_minimum_comes_before_the_failure_rate_and_is_met_to_the_end() -> None:
    from mc_diamond.curriculum import next_task
    config = settings()
    counts = dict.fromkeys(TASKS, 0)
    recent = {"G1": [False], "G2": [False], "G3": [False], "G4": [True]}  # G4 never fails: the failure rate never picks it
    rules = []
    while sum(counts.values()) < config.local_decisions:
        task, rule = next_task(counts, recent, config.local_decisions - sum(counts.values()), config)
        counts[task] += 1000
        rules.append((task, rule))
    assert counts == {"G1": 7000, "G2": 1000, "G3": 1000, "G4": 6000}
    assert rules[-5:] == [("G4", "g4_minimum")] * 5 and ("G4", "g4_minimum") not in rules[:-5]
    # R = D: every remaining block is G4. One block more than the shortfall still follows the failure rate.
    assert next_task({**counts, "G4": 4000}, recent, 2000, config) == ("G4", "g4_minimum")
    assert next_task({**counts, "G4": 4000}, recent, 3000, config) == ("G1", "failure_rate")


def test_curriculum_refuses_budgets_that_cannot_hold_the_first_blocks_or_the_g4_minimum() -> None:
    default = settings()  # PLAN 8.3: 2 rollouts of 128 are the 256 critic-only decisions, 14,744 are left for the actor
    assert default.full_warmup_rollouts * default.ppo.rollout == 256 and default.full_decisions - 256 == 14744
    assert (default.local_decisions, default.first_block, default.block, default.g4_minimum) == (15000, 1000, 1000, 6000)
    with pytest.raises(ValueError, match="first blocks"):
        settings(local_decisions=3000)
    with pytest.raises(ValueError, match="G4 minimum"):
        settings(g4_minimum=13000)  # 1,000 each for G1-G3 leaves 12,000
    with pytest.raises(ValueError, match="warmup"):
        settings(full_decisions=256)


def test_local_table_is_the_main_learners_baseline_from_the_first_rollout_and_never_the_full_one() -> None:
    """User decision 2026-11-15: local advantages are the return to the task's end minus the table, with no critic wait."""
    pytest.importorskip("torch")
    from mc_diamond.learning import EpisodeLearner
    from mc_diamond.nanojev import parameter_hash
    from mc_diamond.schema import PPOConfig
    from test_learning import transition
    from test_model import tiny_adapter
    model = tiny_adapter()
    learner = EpisodeLearner(model, PPOConfig(), 11, table_rate=.02)
    choice = parameter_hash(model.choice)
    done = replace(transition(), bootstrap=False)  # reward 1, the task ends here
    learner.rows = [done, done]
    learner.update()
    first = learner.update_reports[-1]
    assert first["actor_transitions"] == 2 and parameter_hash(model.choice) != choice
    assert first["advantages"] == [1., 1.]  # an empty table reads 0: a rollout is never its own baseline
    assert first["baseline"] == "table" and first["value_rows"] == [["wood", 0., 1.], ["wood", 0., 1.]]
    opened = transition()  # reward 1, discount .5, the task goes on at obs-next
    closing = replace(done, reward=3., state=replace(done.state,
        observation=done.state.observation.model_copy(update={"obs_id": "obs-next"}),
        candidates=done.state.candidates.model_copy(update={"candidates": [
            c.model_copy(update={"source_obs_id": "obs-next"}) for c in done.state.candidates.candidates]})))
    learner.rows = [replace(opened, next_state=closing.state)]
    learner.update()  # cut by the rollout: 1 + .5 * table(next cell) - table(cell), the table holding the two returns of 1
    assert learner.update_reports[-1]["advantages"] == pytest.approx([.5]) and learner.update_reports[-1]["value_rows"] == []
    learner.rows = [closing]
    learner.update()  # the open decision's return is known one rollout later: 1 + .5 * 3, then the closing 3
    assert learner.update_reports[-1]["value_rows"] == [["wood", 1., 2.5], ["wood", 1., 3.]]
    assert learner.update_reports[-1]["config"]["gae_lambda"] == 1. and learner.config.gae_lambda == .95
    full = replace(done, state=replace(done.state, observation=done.state.observation.model_copy(update={"objective_kind": "full"})))
    learner.rows = [full]
    with pytest.raises(ValueError, match="local"):
        learner.update()
    critic = EpisodeLearner(tiny_adapter(), PPOConfig(), 11)  # full, and any learner without a table: the critic's values
    critic.rows = [full]
    critic.update()
    assert critic.update_reports[-1]["advantages"] == pytest.approx([.8]) and "baseline" not in critic.update_reports[-1]


def test_diamond_search_cells_split_on_a_visible_ore_and_a_zone_goal_has_one_cell() -> None:
    """#54 candidates name no new stage; the diamond task reads its ore from the map as collect goals do."""
    pytest.importorskip("torch")
    from mc_diamond.learning import baseline_cell
    from mc_diamond.schema import Goal
    from test_learning import transition
    state = transition().state
    cell = state.observation.observed_map[0]
    diamond = Goal(goal_id="g4", kind="mine_diamond", target="diamond", quantity=1)
    seen = state.observation.model_copy(update={"observed_map": [cell.model_copy(update={"block": "diamond_ore", "visible": True})]})
    assert baseline_cell(replace(state, goal=diamond, observation=seen)) == ("g4", 0., 2)
    assert baseline_cell(replace(state, goal=diamond)) == ("g4", 0., 4)
    zone = Goal(goal_id="g3", kind="descend", target="safe_mining_zone", quantity=1)
    assert baseline_cell(replace(state, goal=zone)) == ("g3", 0., 4)


def test_time_cost_prices_main_training_ticks_on_local_and_full() -> None:
    """User decisions 2026-11-15: 1 per 1,200 active ticks (#57) on local and full, without the pilot's shaped rewards."""
    from mc_diamond.rewards import RewardLedger
    from mc_diamond.schema import Goal
    from test_learning import observation, step
    wood = Goal(goal_id="wood", kind="collect", target="oak_log", quantity=1)
    local = observation(remaining_ticks=3600)
    priced = RewardLedger(local, tick_cost=1 / 1200).compute(local, wood, step(local, 120), goal_completed=False)
    assert priced.components == {"time": pytest.approx(-.1)}  # 120 ticks; no collect or approach reward outside pilots
    full = observation(objective_kind="full", remaining_ticks=36000)
    assert RewardLedger(full, tick_cost=1 / 1200).compute(full, wood, step(full, 120), goal_completed=False).components \
        == {"time": pytest.approx(-.1)}
    old = RewardLedger(full).compute(full, wood, step(full, 120), goal_completed=False)
    assert old.components == {"time": pytest.approx(-.006)}  # None: PLAN 8.1's old 0.001 per active second
    assert settings().tick_cost == pytest.approx(1 / 1200) and settings(tick_cost=None).tick_cost is None


def write_task(directory: Path, name: str, *, objective: str = "local", succeeds: bool = True,
               fixture: dict[str, object] | None = None) -> Path:
    """32 scripted decisions: three cobblestone on the way to the goal, or none and the task time runs out."""
    template = json.loads(Path("fixtures/model_episode.json").read_text())
    budget = 1800 if succeeds and objective == "local" else 640  # 640: the 32nd decision is also the time limit
    initial = {**template["initial"], "remaining_ticks": budget, "objective_kind": objective}
    steps = []
    for i in range(1, 33):
        step = {**template["steps"][0], "terminated": False, "reason": "macro_completed", "source_obs_id": f"obs-{i - 1}",
                "events": [{"kind": "acquired", "item": "cobblestone", "quantity": 1, "event_id": f"stone-{i}", "source": "mock"}]
                if succeeds and i in (8, 16, 32) else [{"kind": "stopped", "source": "mock"}]}
        step["observation"] = {**initial, "obs_id": f"obs-{i}", "active_ticks": i * 20, "remaining_ticks": budget - i * 20,
                               "inventory": {"wooden_pickaxe": 1, "cobblestone": succeeds * sum(i >= n for n in (8, 16, 32))},
                               "tool": "wooden_pickaxe",
                               "observed_map": [{**cell, "block": "stone"} for cell in initial["observed_map"]]}
        step["stop_evidence"] = [f"obs-{i}", step["reason"]]
        if i == 1 and fixture and fixture.get("cancel_first"):
            step.update(cancelled=True, reason="cancelled_reselect", events=[{"kind": "wait", "source": "mock"}],
                        stop_evidence=["obs-1", "cancelled_reselect"])
        steps.append(step)
    (directory / f"{name}.json").write_text(json.dumps({"initial": initial, "steps": steps, **(fixture or {})}))
    path = directory / f"{name}.yaml"
    path.write_text(yaml.safe_dump({"backend": "mock", "fixture": f"{name}.json", "max_decisions": 3600,
        "goal": {"goal_id": f"{name}-stone", "kind": "collect", "target": "cobblestone", "quantity": 3}}))
    return path


def train(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
          fixtures: dict[str, dict[str, object]] | None = None, *, c4_settings: dict[str, Any] | None = None,
          **settings: object) -> tuple[int, dict[str, Any], dict[str, Any], Any]:
    pytest.importorskip("torch")
    from mc_diamond.cli import main
    from mc_diamond.nanojev import NanoJevAdapter, parameter_hash
    from test_model import tiny_adapter
    model = tiny_adapter()

    class Tokenizer:
        eos_token_id = 1
        pad_token_id = 0

        def encode(self, value: str, add_special_tokens: bool) -> list[int]:
            return [ord(c) % 128 for c in value]

    model.tokenizer = Tokenizer()
    # Replace only the unavailable downloaded model boundary; RPC, candidates, rewards, the table and PPO are real.
    first = [model]
    public = copy.deepcopy(model)
    monkeypatch.setattr(NanoJevAdapter, "load", classmethod(lambda cls, root: first.pop() if first else copy.deepcopy(public)))
    for task in TASKS:  # G2 never reaches its goal: its failure rate draws the free blocks
        write_task(tmp_path, task, succeeds=task != "G2", fixture=(fixtures or {}).get(task))
    c4 = write_task(tmp_path, "C4", objective="full", fixture=(fixtures or {}).get("C4"))
    if c4_settings is not None:
        c4.write_text(yaml.safe_dump({**yaml.safe_load(c4.read_text()), **c4_settings}))
    config = tmp_path / "curriculum.yaml"
    config.write_text(yaml.safe_dump({"tasks": {task: f"{task}.yaml" for task in TASKS}, "full": "C4.yaml",
        "local_decisions": 256, "first_block": 32, "block": 32, "g4_minimum": 96, "full_decisions": 96,
        "full_warmup_rollouts": 2, "ppo": {"rollout": 16}, **settings}))
    initial = {"backbone": parameter_hash(model.backbone), "choice": parameter_hash(model.choice)}
    monkeypatch.setattr(sys, "argv", ["mc-diamond", "train", "--config", str(config), "--output", str(tmp_path / "run")])
    status = main()
    last = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert last["type"] == "training_summary"
    summary = json.loads((tmp_path / "run" / "summary.json").read_text())
    assert parameter_hash(model.backbone) == initial["backbone"] and last["data"]["phase"] == summary["phase"]
    return status, summary, initial, model


def test_train_saves_the_exact_full_midpoint_without_resetting_and_bootstraps_the_final_cut(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    status, summary, _, _ = train(tmp_path, monkeypatch, capsys, full_decisions=94, diagnostic_runs=1)
    assert status == 0
    candidates = summary["checkpoint_candidates"]
    assert [(key, candidates[key]["decisions"]) for key in ("local", "full_mid", "final")] == [
        ("local", 256), ("full_mid", 47), ("final", 94)]
    assert all(Path(value["path"]).is_file() for value in candidates.values())
    full = [row for row in summary["episodes"] if row["phase"] == "full"]
    assert [row["decisions"] for row in full] == [32, 32, 30]
    assert candidates["full_mid"]["attempt_id"] == full[1]["attempt_id"]
    assert len(summary["full"]["updates"]) == 6
    with gzip.open(full[-1]["trace"], "rt") as handle:
        trace = list(map(json.loads, handle))
    transitions = [entry["data"] for entry in trace if entry["type"] == "transition"]
    assert full[-1]["reason"] == "decision_limit" and not full[-1]["success"]
    assert transitions[-1]["bootstrap"] and transitions[-1]["next_state"] is not None
    reset, = [entry["data"] for entry in trace if entry["type"] == "boundary_reset"]
    assert reset["active_ticks"] == 0 and reset["attempt_id"] != full[-1]["attempt_id"]


def test_full_warmup_counts_returned_decisions_and_still_flushes_a_midpoint_inside_warmup(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    status, summary, _, _ = train(tmp_path, monkeypatch, capsys, {"C4": {"cancel_first": True}},
        local_decisions=36, first_block=9, block=9, g4_minimum=9, diagnostic_runs=1, full_decisions=58)
    assert status == 0 and summary["checkpoint_candidates"]["full_mid"]["decisions"] == 29
    full = [row for row in summary["episodes"] if row["phase"] == "full"]
    assert [(row["decisions"], row["selections"]) for row in full] == [(31, 32), (27, 28)]
    warmup = [update for update in summary["full"]["updates"] if update["config"]["critic_only"]]
    assert [update["collected_decisions"] for update in warmup] == [16, 13, 3]
    assert sum(update["valid_transitions"] for update in warmup) == 34
    assert all(not update["actor_transitions"] and not update["choice_changed"] for update in warmup)


@pytest.mark.parametrize("in_flight", [True, False])
def test_train_preserves_the_discarded_provider_charge_even_without_a_planner_trace(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], in_flight: bool) -> None:
    from mc_diamond import curriculum, jev
    from mc_diamond.schema import JevConfig

    ledger = tmp_path / "jev_ledger.jsonl"
    original_init = jev.Ledger.__init__

    def init_ledger(self: Any, config: JevConfig) -> None:
        assert config.ledger == JevConfig().ledger and config.cap_usd == .4 and config.max_call_usd == .4
        original_init(self, config.model_copy(update={"ledger": str(ledger)}))

    def post(*_args: Any) -> tuple[int, dict[str, Any]]:
        if in_flight:
            raise KeyboardInterrupt
        return 200, {"model": "deepseek/deepseek-v4.1-flash-1017", "usage": {"cost": .0025}}

    emit = getattr(curriculum, "emit")

    def trace(kind: str, data: Any) -> None:
        if kind == "planner_call":
            raise KeyboardInterrupt
        emit(kind, data)

    monkeypatch.setattr(jev, "api_key", lambda: "test-only-key")
    monkeypatch.setattr(jev, "http", lambda *_args: post)
    monkeypatch.setattr(jev.Ledger, "__init__", init_ledger)
    monkeypatch.setattr(jev, "shared_ledger_path", lambda: ledger)
    monkeypatch.setattr(curriculum, "emit", trace)
    budget = {"cap_usd": .4, "max_call_usd": .4}
    status, summary, _, _ = train(tmp_path, monkeypatch, capsys, local_decisions=36, first_block=9, block=9,
        g4_minimum=9, diagnostic_runs=1, full_decisions=42, full_warmup_rollouts=1,
        c4_settings={"planner": {"backend": "deepseek"}, "jev": budget})
    assert status == 130
    totals = jev.Ledger(JevConfig.model_validate(budget)).totals()
    assert totals["requests"] == summary["discarded_attempts"]["api_calls"] == 1
    assert totals["unconfirmed_requests"] == summary["discarded_attempts"]["api_unconfirmed_calls"] == int(in_flight)
    assert totals["charged_usd"] == summary["discarded_attempts"]["api_charged_usd"] == (.4 if in_flight else .0025)


@pytest.mark.parametrize("fault", ["collect", "update", "save", "abrupt", "reset", "midpoint", "final"])
def test_train_resume_rolls_back_the_attempt_but_preserves_its_execution(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fault: str) -> None:
    torch = pytest.importorskip("torch")
    from mc_diamond import curriculum, episode
    from mc_diamond.cli import main
    from mc_diamond.nanojev import parameter_hash

    options: dict[str, Any] = {"local_decisions": 36, "first_block": 9, "block": 9, "g4_minimum": 9,
                              "diagnostic_runs": 1, "full_decisions": 42, "full_warmup_rollouts": 1,
                              "ppo": {"rollout": 16}}
    clean = tmp_path / "clean"
    clean.mkdir()
    status, reference, _, _ = train(clean, monkeypatch, capsys, **options)
    assert status == 0
    interrupted = tmp_path / "interrupted"
    interrupted.mkdir()
    fired = False
    episode_id = ""
    checkpoints = 0

    def interrupt() -> None:
        nonlocal fired
        if not fired:
            fired = True
            raise KeyboardInterrupt

    emit = episode.emit
    trainer_emit = getattr(curriculum, "emit")
    adam_step = torch.optim.Adam.step
    replace_file = os.replace

    def trace(kind: str, data: Any) -> None:
        nonlocal episode_id
        emit(kind, data)
        if kind == "reset":
            episode_id = data.episode_id
            if fault == "reset" and episode_id.startswith("local-G3"):
                interrupt()
        if fault == "collect" and kind == "reward" and episode_id.startswith("local-G2"):
            interrupt()

    def checkpoint_event(kind: str, data: Any) -> None:
        trainer_emit(kind, data)
        if kind == "checkpoint_candidate" and (fault, data["label"]) in {("midpoint", "full_mid"), ("final", "final")}:
            interrupt()

    def update(optimizer: Any, *args: Any, **kwargs: Any) -> Any:
        result = adam_step(optimizer, *args, **kwargs)
        if fault == "update":
            interrupt()
        return result

    def replace_path(source: Any, target: Any, **kwargs: Any) -> None:
        nonlocal checkpoints
        if fault in {"save", "abrupt"} and Path(target).name == "recovery.pt":
            checkpoints += 1
            if checkpoints == 3:
                if fault == "abrupt":
                    raise SystemExit(99)
                interrupt()
        replace_file(source, target, **kwargs)

    monkeypatch.setattr(episode, "emit", trace)
    monkeypatch.setattr(curriculum, "emit", checkpoint_event)
    monkeypatch.setattr(torch.optim.Adam, "step", update)
    monkeypatch.setattr(os, "replace", replace_path)
    if fault == "abrupt":
        with pytest.raises(SystemExit, match="99"):
            train(interrupted, monkeypatch, capsys, **options)
        before = json.loads((interrupted / "run" / "summary.json").read_text())
    else:
        status, before, _, _ = train(interrupted, monkeypatch, capsys, **options)
        assert fired and status == 130 and before["phase"] == "interrupted"
    assert before["local"]["decisions"] == (36 if fault in {"midpoint", "final"} else 9)
    if fault == "final":
        assert before["full"]["decisions"] == 32 and "final" not in before["checkpoint_candidates"]

    monkeypatch.setattr(sys, "argv", [*sys.argv, "--resume"])
    if fault == "save":
        fixture = interrupted / "G1.json"
        original = fixture.read_bytes()
        fixture.write_bytes(original + b"\n")
        assert main() == 2
        assert "task configuration mismatch" in capsys.readouterr().out
        fixture.write_bytes(original)
    assert main() == 0
    run = interrupted / "run"
    summary = json.loads((run / "summary.json").read_text())
    assert summary["phase"] == "completed"
    assert summary["wall_seconds"] > before["wall_seconds"]
    assert summary["wall_time_complete"] is (fault != "abrupt")
    def timeless(phase: dict[str, Any]) -> dict[str, Any]:  # update durations are measured, not reproduced
        return {**phase, "updates": [{k: v for k, v in u.items() if k != "seconds"} for u in phase["updates"]]}
    assert timeless(summary["local"]) == timeless(reference["local"]) and timeless(summary["full"]) == timeless(reference["full"])
    accounting = summary["training_decisions"]
    assert accounting["committed"] == 78 and accounting["discarded"] > 0
    assert accounting["physical"] == accounting["committed"] + accounting["discarded"]
    discarded, = [attempt for attempt in summary["attempts"] if attempt["status"] == "discarded" and attempt["decisions"]]
    retried, = [row for row in summary["episodes"] if row["attempt_id"] == discarded["attempt_id"].split(":")[0] + ":2"]
    assert discarded["wall_seconds"] > 0 and Path(retried["trace"]).is_file()
    from test_model import tiny_adapter
    model = tiny_adapter()
    model.load_heads(run / "final.safetensors")
    resumed = parameter_hash(model)
    model.load_heads(clean / "run" / "final.safetensors")
    assert parameter_hash(model) == resumed
    if fault in {"midpoint", "final"}:
        label, count = ("full_mid", 21) if fault == "midpoint" else ("final", 42)
        candidates = [entry for entry in summary["checkpoint_history"] if entry["label"] == label]
        assert [(c["status"], c["decisions"]) for c in candidates] == [("discarded", count), ("committed", count)]
        assert Path(candidates[0]["path"]).is_file()
        assert summary["checkpoint_candidates"][label]["attempt_id"] == retried["attempt_id"]


@pytest.mark.parametrize("truncate_trace", [False, True])
def test_completed_backend_step_is_counted_when_its_reply_is_lost(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], truncate_trace: bool) -> None:
    from mc_diamond import curriculum

    run_one = getattr(curriculum, "run_one")

    def run_and_maybe_truncate(*args: Any, **kwargs: Any) -> Any:
        row = run_one(*args, **kwargs)
        if truncate_trace and row["attempt_id"] == "local-G2-2:1":
            trace = Path(row["trace"])
            trace.write_bytes(trace.read_bytes()[:12])
        return row

    monkeypatch.setattr(curriculum, "run_one", run_and_maybe_truncate)
    status, summary, _, _ = train(tmp_path, monkeypatch, capsys, {"G2": {"lose_reply_attempts": ["local-G2-2:1"]}},
        local_decisions=36, first_block=9, block=9, g4_minimum=9, diagnostic_runs=1, full_decisions=30,
        full_warmup_rollouts=1)
    assert status == 0
    lost, = [row for row in summary["attempts"] if row["status"] == "discarded"]
    assert lost["attempt_id"] == "local-G2-2:1" and lost["decisions"] == 1 and lost["active_ticks"] == 20
    assert lost["unreturned_selections"] == 1
    assert summary["training_decisions"] == {"committed": 66, "discarded": 1, "physical": 67, "complete": not truncate_trace}


def test_interrupted_model_loading_remains_in_resume_wall_time(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from mc_diamond.cli import main
    from mc_diamond.nanojev import NanoJevAdapter

    status, summary, _, _ = train(tmp_path, monkeypatch, capsys, local_decisions=36, first_block=9, block=9,
        g4_minimum=9, diagnostic_runs=1, full_decisions=30, full_warmup_rollouts=1)
    assert status == 0
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--resume"])

    def interrupted_load(*_args: Any) -> Any:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(NanoJevAdapter, "load", classmethod(interrupted_load))
        assert main() == 130
    interrupted = json.loads((tmp_path / "run" / "session.json").read_text())
    assert interrupted["wall_seconds"] > summary["wall_seconds"]
    assert main() == 0
    resumed = json.loads((tmp_path / "run" / "summary.json").read_text())
    assert resumed["wall_seconds"] > interrupted["wall_seconds"]


def test_public_train_runs_local_blocks_the_connection_diagnostic_and_full_warmup_on_the_mock_backend(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from mc_diamond.nanojev import parameter_hash
    status, summary, initial, model = train(tmp_path, monkeypatch, capsys)
    assert status == 0 and summary["phase"] == "completed" and summary["error"] is None and summary["mock"]
    local, diagnostic, full = summary["local"], summary["diagnostic"], summary["full"]
    # First 32 each, then G2's failure rate, then the G4 minimum of 96 takes whatever is left.
    assert [(b["task"], b["rule"], b["decisions"]) for b in local["blocks"]] == [
        ("G1", "first", 32), ("G2", "first", 32), ("G3", "first", 32), ("G4", "first", 32),
        ("G2", "failure_rate", 32), ("G2", "failure_rate", 32), ("G4", "g4_minimum", 32), ("G4", "g4_minimum", 32)]
    assert {task: row["decisions"] for task, row in local["tasks"].items()} == {"G1": 32, "G2": 96, "G3": 32, "G4": 96}
    assert local["decisions"] == 256 and local["tasks"]["G2"]["successes"] == 0 and local["tasks"]["G4"]["successes"] == 3
    assert all(row["decisions"] == row["actor_transitions"] + row["forced_decisions"] for row in local["tasks"].values())
    # The local time cost: 640 ticks cost 640/1200 beside G1's +1; G2 never succeeds and pays the 640 ticks only.
    first = {e["task"]: e for e in reversed(summary["episodes"]) if e["phase"] == "local"}
    assert first["G1"]["reward_total"] == pytest.approx(1 - 640 / 1200) and first["G2"]["reward_total"] == pytest.approx(-640 / 1200)
    # Local: the table is the baseline, so the actor learns from the first rollout of every task (no critic-only rollout).
    updates = local["updates"]
    assert len(updates) == 16 and all(u["baseline"] == "table" and not u["config"]["critic_only"] for u in updates)
    assert updates[0]["actor_transitions"] > 0 and updates[0]["choice_changed"]
    # Local end: G1-G3 five runs each and one full connection run. G2 failing all five is recorded, not a reason to hold.
    runs = diagnostic["runs"]
    assert [(task, sum(r["task"] == task for r in runs)) for task in ("G1", "G2", "G3", "C4")] == [
        ("G1", 5), ("G2", 5), ("G3", 5), ("C4", 1)]
    assert diagnostic["successes"] == {"G1": 5, "G2": 0, "G3": 5, "C4": 1}
    assert diagnostic["decision"] == "proceed" and diagnostic["problems"] == [] and all(r["valid"] for r in runs)
    assert len({r["seed"] for r in runs if r["task"] == "G1"}) == 5
    # Full: the first two rollouts train the full critic only, then the actor learns on the rest.
    assert (full["decisions"], full["warmup_decisions"], full["actor_decisions"]) == (96, 32, 64)
    # The same price on full (user decision 2026-11-15): C4's mock goal pays +0.5 and its 640 ticks cost 640/1,200.
    totals = [e["reward_total"] for e in summary["episodes"] if e["phase"] == "full"]
    assert totals == [pytest.approx(.5 - 640 / 1200)] * len(totals) and totals
    reports = full["updates"]
    assert len(reports) == 6 and [r["config"]["critic_only"] for r in reports] == [True, True, False, False, False, False]
    assert all(r["actor_transitions"] == 0 and not r["choice_changed"] and r["critic_changed"] for r in reports[:2])
    assert all(r["actor_transitions"] > 0 and "baseline" not in r for r in reports[2:])
    assert full["warmup"] == {"choice_unchanged": True, "full_critic_changed": True, "local_critic_unchanged": True}
    assert full["local_critic_unchanged"] and full["actor_transitions"] == sum(r["actor_transitions"] for r in reports) > 0
    assert summary["backbone_unchanged"] and parameter_hash(model.choice) != initial["choice"]
    for name in ("initial", "local", "final"):
        assert (tmp_path / "run" / f"{name}.safetensors").exists()
    assert all(Path(e["trace"]).exists() for e in summary["episodes"])
    assert sum(e["phase"] == "local" for e in summary["episodes"]) == 8 and summary["main_training_lock"] is None


def test_a_server_error_in_the_connection_diagnostic_is_retried_once_and_holds_full_when_it_repeats(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    status, summary, _, _ = train(tmp_path, monkeypatch, capsys, {
        "G1": {"server_error_attempts": ["diagnostic-G1-2:1"]},  # recovers on the retry
        "G3": {"server_error_attempts": ["diagnostic-G3-1:1", "diagnostic-G3-1:2"]}})
    diagnostic = summary["diagnostic"]
    assert status == 1 and summary["phase"] == "held" and summary["full"] is None and summary["error"] is None
    assert diagnostic["decision"] == "hold" and diagnostic["problems"] == ["diagnostic_error"]
    assert [r["attempt_id"] for r in diagnostic["runs"] if r["task"] == "G1"][1:3] == ["diagnostic-G1-2:1", "diagnostic-G1-2:2"]
    assert diagnostic["successes"]["G1"] == 5 and diagnostic["successes"]["G3"] == 4
    assert (tmp_path / "run" / "local.safetensors").exists() and not (tmp_path / "run" / "final.safetensors").exists()


def test_actual_main_training_is_refused_until_the_experiment_lock_and_only_with_the_fixed_tasks(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from mc_diamond.cli import main

    def run(config: Path) -> tuple[int, dict[str, Any]]:
        monkeypatch.setattr(sys, "argv", ["mc-diamond", "train", "--config", str(config), "--output", str(tmp_path / config.stem)])
        status = main()
        return status, json.loads(capsys.readouterr().out.splitlines()[-1])["data"]

    status, summary = run(Path("configs/curriculum.yaml"))  # the shipped tasks are the fixed ones: only the lock is missing
    assert status == 2 and "experiment lock" in summary["error"] and not (tmp_path / "curriculum").exists()
    raw = yaml.safe_load(Path("configs/curriculum.yaml").read_text())
    wrong = yaml.safe_load((Path("configs") / raw["tasks"]["G1"]).read_text())
    wrong["goal"]["quantity"] = 3
    (tmp_path / "g1.yaml").write_text(yaml.safe_dump(wrong))
    changed = tmp_path / "changed.yaml"
    changed.write_text(yaml.safe_dump({**raw, "tasks": {**{k: str(Path("configs").resolve() / v) for k, v in raw["tasks"].items()},
                                                         "G1": "g1.yaml"}, "full": str(Path("configs").resolve() / raw["full"])}))
    status, summary = run(changed)
    assert status == 2 and "fixed task" in summary["error"]
