"""T15 (#16): pre-G4 and the initial A/J diagnostic through the public CLI, on the mock backend only."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

FIXTURE = str(Path("fixtures/model_episode.json").resolve())  # two observed logs: two candidates, one acquiring step
LOG = {"goal_id": "task", "kind": "collect", "target": "oak_log", "quantity": 1}


def tiny_model(monkeypatch: pytest.MonkeyPatch) -> Any:
    pytest.importorskip("torch")
    from mc_diamond.nanojev import NanoJevAdapter
    from test_model import tiny_adapter
    model = tiny_adapter()

    class Tokenizer:
        eos_token_id, pad_token_id = 1, 0

        def encode(self, value: str, add_special_tokens: bool) -> list[int]:
            return [ord(c) % 128 for c in value]
    model.tokenizer = Tokenizer()
    monkeypatch.setattr(NanoJevAdapter, "load", classmethod(lambda cls, root: model))
    return model


def run(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    from mc_diamond.cli import main
    monkeypatch.setattr(sys, "argv", ["mc-diamond", *argv])
    return main()


def write(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data))
    return path


def test_pretrain_g4_runs_two_fixed_goal_episodes_without_a_planner_and_keeps_the_initial_actor(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mc_diamond.nanojev import parameter_hash
    model = tiny_model(monkeypatch)
    before = parameter_hash(model)
    config = write(tmp_path / "g4.yaml", {"backend": "mock", "fixture": FIXTURE, "max_decisions": 8, "goal": LOG,
                                          "model": {"checkpoint": str(tmp_path), "seed": 16000}})
    assert run(monkeypatch, "diagnose-g4", "--phase", "pretrain", "--config", str(config), "--output", str(tmp_path / "g4")) == 0
    summary = json.loads((tmp_path / "g4/summary.json").read_text())
    assert summary["mock"] and summary["planner_calls"] == 0 and summary["diamond_required"] is False
    assert summary["actor"]["initial"] == summary["actor"]["final"]
    assert summary["actor"]["initial"]["all"] == parameter_hash(model) == before
    assert [e["seed"] for e in summary["episodes"]] == [16000, 16001]
    for episode in summary["episodes"]:
        assert Path(episode["trace"]).exists() and episode["stats"]["decisions"] == 1
        assert episode["stats"]["offered"] == {"mine_visible_cluster": 2} and episode["stats"]["multi_candidate"] == 1
        assert sum(episode["stats"]["chosen"].values()) == 1 and episode["stats"]["step_reasons"]
        # Real-log replay of the shared reward rules: the acquiring event completes the goal and pays the local success.
        [link] = episode["rewards"]["completions"]
        assert link["linked"] and link["status"] == "paid" and link["events"] == ["acquired:oak_log*1"] and link["reward"]["success"] == 1.0
    planned = write(tmp_path / "planned.yaml", {"backend": "mock", "fixture": FIXTURE, "goal": LOG,
                                                "planner": {"backend": "scripted", "outputs": []}})
    assert run(monkeypatch, "diagnose-g4", "--phase", "pretrain", "--config", str(planned), "--output", str(tmp_path / "x")) == 2


def initial_config(tmp_path: Path, pre_g4: Path | None = None) -> Path:
    reply = json.dumps({"kind": "collect", "target": "oak_log", "quantity": 1})
    c4 = write(tmp_path / "c4.yaml", {
        "backend": "mock", "fixture": FIXTURE, "max_decisions": 8, "goal": LOG, "model": {"checkpoint": str(tmp_path), "seed": 11},
        "planner": {"backend": "scripted", "outputs": [reply] * 4},
        "jev": {"mode": "sampling", "ledger": str(tmp_path / "ledger.jsonl"), "reserve_usd": 9.0}})
    reset = write(tmp_path / "reset.yaml", {"backend": "mock", "fixture": FIXTURE, "goal": LOG})
    return write(tmp_path / "initial.yaml", {"c4": str(c4), "resets": dict.fromkeys(
        ["initial_resource", "iron", "descent", "exploration"], str(reset)), "pre_g4": str(pre_g4) if pre_g4 else None})


class Api:
    """Answers every Jev request with a full distribution over exactly the keys it was sent."""

    def __init__(self, status: int = 200) -> None:
        self.status, self.requests = status, 0

    def __call__(self, url: str, body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        self.requests += 1
        if self.status != 200:
            return self.status, {"error": {"message": "no access"}}
        keys = list(body["questions"]["action"]["criteria"]) if body else []
        action = {"type": "choice", "choice": keys[0], "confidence": .5, "probabilities": {k: 1 / len(keys) for k in keys}}
        return 200, {"id": "gen", "model": "typesafe/jev-1.13", "provider": "TypeSafe", "answers": {"action": action},
                     "usage": {"input_tokens": 300, "output_tokens": 0, "cost": .00002}}


def test_initial_diagnostic_runs_short_c4_for_a_and_j_and_gives_both_the_same_saved_states(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mc_diamond import jev
    from mc_diamond.nanojev import parameter_hash
    model = tiny_model(monkeypatch)
    before, api = parameter_hash(model), Api()
    monkeypatch.setattr(jev, "api_key", lambda: "test-key")
    monkeypatch.setattr(jev, "http", lambda key, timeout: api)
    monkeypatch.setattr(jev, "shared_ledger_path", lambda: tmp_path / "ledger.jsonl")
    output = tmp_path / "initial"
    assert run(monkeypatch, "diagnose-initial", "--groups", "A,J", "--config", str(initial_config(tmp_path)),
               "--output", str(output)) == 0
    summary = json.loads((output / "summary.json").read_text())
    assert summary["mock"] and summary["actor"]["initial"] == summary["actor"]["final"]
    assert summary["actor"]["initial"]["all"] == before
    for group in "AJ":
        c4 = summary["groups"][group]
        assert c4["status"] == "run" and Path(c4["trace"]).exists()
        assert c4["goals"]["sources"] == {"planner": 1} and c4["goals"]["initial_errors"] == {} and c4["goals"]["repeated_planner_errors"] == {}
        assert c4["stats"]["decisions"] == 1 and c4["highest_stage"] == 1 and c4["rewards"]["completions"][0]["linked"]
    assert summary["groups"]["A"]["cost_usd"] == 0 and summary["groups"]["J"]["cost_usd"] == pytest.approx(.00002)
    states = {s["situation"]: s for s in json.loads((output / "action_states.json").read_text())}
    assert list(states) == ["initial_resource", "crafting", "iron", "descent", "exploration", "retry"]
    for name in ("initial_resource", "iron", "descent", "exploration"):  # taken at a task reset, before any output
        state = states[name]
        assert state["source"].startswith("reset:") and len(state["candidates"]["candidates"]) == 2
        ids = [c["candidate_id"] for c in state["candidates"]["candidates"]]
        assert set(state["A"]["probabilities"]) == set(ids) and state["A"]["argmax"] in ids
        assert set(state["J"]["probabilities"]) == set(ids) and state["J"]["chosen"] in ids
    assert states["crafting"]["source"] is None and states["retry"]["source"] is None  # not reached: recorded, not made up
    planner_states = {s["situation"]: s for s in json.loads((output / "planner_states.json").read_text())}
    assert planner_states["initial_resource"]["trigger"] == "episode_start"
    assert planner_states["initial_resource"]["messages"][1]["role"] == "user"
    assert planner_states["initial_resource"]["requests"][0]["error"] is None
    assert planner_states["replan"]["source"] is None
    # J's C4 decision plus the four reset states: every paid request is in the shared ledger.
    assert summary["jev"]["ledger_this_run"]["requests"] == api.requests == 5


def test_unavailable_jev_still_runs_a_and_records_what_stays_unverified(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mc_diamond import jev
    tiny_model(monkeypatch)
    monkeypatch.setattr(jev, "api_key", lambda: "test-key")
    monkeypatch.setattr(jev, "http", lambda key, timeout: Api(403))
    monkeypatch.setattr(jev, "shared_ledger_path", lambda: tmp_path / "ledger.jsonl")
    output = tmp_path / "initial"
    assert run(monkeypatch, "diagnose-initial", "--groups", "A,J", "--config", str(initial_config(tmp_path)),
               "--output", str(output)) == 1
    summary = json.loads((output / "summary.json").read_text())
    assert summary["groups"]["A"]["status"] == "run"
    assert summary["groups"]["J"]["status"] == "jev_unavailable"
    assert {"Q2_B_vs_J", "Q3_J_vs_F", "Q4_B_vs_F"} <= set(summary["unverified"])
    states = json.loads((output / "action_states.json").read_text())
    assert all("A" in s for s in states if s["source"]) and not any("J" in s for s in states)


def test_reward_replay_separates_rule_deduplicated_completions_from_broken_links() -> None:
    """Replay on logged rows: a second completion of the same local task is unpaid by rule, not a broken link."""
    from mc_diamond.initial_diagnostics import link_rewards
    fixture = json.loads(Path(FIXTURE).read_text())
    step = fixture["steps"][0]
    goal = {"goal_id": "task:1", "kind": "collect", "target": "oak_log", "quantity": 1, "source": "fixed"}
    rows = [{"type": "reset", "data": fixture["initial"]}, {"type": "observation", "data": fixture["initial"]},
            {"type": "goal", "data": goal}, {"type": "step", "data": step},
            {"type": "observation", "data": fixture["initial"]}, {"type": "goal", "data": {**goal, "goal_id": "task:2"}},
            {"type": "step", "data": step}]
    replay = link_rewards(rows)
    assert [c["status"] for c in replay["completions"]] == ["paid", "already_paid_by_rule"]
    assert replay["completions_without_reward"] == 0 and replay["rewards_without_completion"] == 0
