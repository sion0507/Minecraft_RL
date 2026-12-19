"""T19 (#20): the benchmark runs the training code, the budget follows PLAN §11.2, and the lock gates the main run."""

import copy
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from test_curriculum import TASKS, write_task


def test_ladder_takes_the_first_fitting_step_and_reports_the_shortfall_when_none_fits() -> None:
    from mc_diamond.experiment import plan_ladder
    walls = {"A": 3600., "J": 3600., "F": 3600., "S": 3600., "G4": 1800.}  # one hour per C4 run, half an hour per G4 run
    cost = {"J": .1, "F": .1}

    def chosen(fixed: float, usd: float = 10.) -> dict[str, Any]:
        return plan_ladder(fixed, walls, 140., cost, usd, 0.)
    # core: 12 A/B + 10 J/F + 6 G4/2 + 1 S = 26 h of final runs; 3 checkpoints x 3 runs = 9 h, 2 = 6 h
    assert chosen(105.)["chosen"]["hours"] == pytest.approx(140.)
    assert (chosen(105.)["chosen"]["scale"], chosen(105.)["chosen"]["checkpoints"]) == ("core", 3)
    assert (chosen(108.)["chosen"]["scale"], chosen(108.)["chosen"]["checkpoints"]) == ("core", 2)
    reduced = chosen(115.)  # reduced: 8 + 6 + 3 + 1 = 18 h of final runs, 6 h of checkpoints
    assert (reduced["chosen"]["scale"], reduced["feasible"]) == ("reduced", True) and reduced["chosen"]["hours"] == pytest.approx(139.)
    short = chosen(120.)
    assert not short["feasible"] and short["shortfall_hours"] == pytest.approx(4.) and short["chosen"]["scale"] == "reduced"
    # The Jev cap alone also moves down the ladder: core costs 5 x 0.2, reduced 3 x 0.2.
    assert chosen(100., usd=.7)["chosen"]["scale"] == "reduced" and not chosen(100., usd=.5)["feasible"]
    # No time limit (user decision 2026-12-20): any hours keep the core plan; only the Jev cap moves it.
    unlimited = plan_ladder(1000., walls, None, cost, 10., 0.)
    assert unlimited["feasible"] and (unlimited["chosen"]["scale"], unlimited["chosen"]["checkpoints"]) == ("core", 3)
    assert plan_ladder(1000., walls, None, cost, .7, 0.)["chosen"]["scale"] == "reduced"
    with_margin = plan_ladder(100., walls, 140., cost, 10., .2)["options"][0]
    assert with_margin["hours"] == pytest.approx(100. + 1.2 * 35.) and with_margin["usd"] == pytest.approx(1.2)


def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Mock tasks, a small benchmark curriculum beside the PLAN-size main one, a ledger and the experiment config."""
    pytest.importorskip("torch")
    from mc_diamond import experiment, jev
    from mc_diamond.nanojev import NanoJevAdapter
    from test_model import tiny_adapter

    class Tokenizer:
        eos_token_id = 1
        pad_token_id = 0

        def encode(self, value: str, add_special_tokens: bool) -> list[int]:
            return [ord(c) % 128 for c in value]

    model = tiny_adapter()
    model.tokenizer = Tokenizer()
    monkeypatch.setattr(NanoJevAdapter, "load", classmethod(lambda cls, root: copy.deepcopy(model)))
    for task in TASKS:
        write_task(tmp_path, task)
    write_task(tmp_path, "C4", objective="full")
    shared = {"tasks": {task: f"{task}.yaml" for task in TASKS}, "full": "C4.yaml"}
    (tmp_path / "benchmark.yaml").write_text(yaml.safe_dump({**shared, "local_decisions": 128, "first_block": 32, "block": 32,
        "g4_minimum": 32, "full_decisions": 80, "full_warmup_rollouts": 2, "diagnostic_runs": 1, "ppo": {"rollout": 16},
        "model": {"checkpoint": "nanojev", "mode": "sampling", "seed": 20020}}))
    (tmp_path / "curriculum.yaml").write_text(yaml.safe_dump({**shared, "model": {"checkpoint": "nanojev", "seed": 11}}))
    ledger = tmp_path / "ledger.jsonl"
    rows = [{"context": "c4", "status": 200, "cost_usd": .0003, "latency_seconds": .6}] * 4 + [
        {"context": "f", "status": 200, "cost_usd": .0006, "latency_seconds": 1.2}] * 2
    ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
    monkeypatch.setattr(experiment, "Ledger", lambda config: jev.Ledger(config.model_copy(update={"ledger": str(ledger)})))
    final = yaml.safe_load((tmp_path / "C4.yaml").read_text())
    (tmp_path / "final_c4.yaml").write_text(yaml.safe_dump({**final, "jev": {"mode": "sampling", "seed": 7}}))
    (tmp_path / "evaluation.yaml").write_text(yaml.safe_dump({"episodes": {"C4": "final_c4.yaml", "G4": "G4.yaml"},
        "scale": "core", "evaluation_seeds": [21001, 21002, 21003, 21004, 21005], "g4_seeds": [21101, 21102, 21103]}))
    (tmp_path / "experiment.yaml").write_text(yaml.safe_dump({
        "curriculum": "curriculum.yaml", "benchmark": "benchmark.yaml", "benchmark_output": "bench",
        "budget_output": "budget.json", "evaluation": "evaluation.yaml", "information_audit": "audit.jsonl",
        "jev_contexts": ["c4"], "f_planner_contexts": ["f"], "checkpoint_seeds": [17001, 17002, 17003],
        "unverified": ["Generalisation beyond the fixed world"]}))
    return tmp_path / "experiment.yaml"


def cli(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any]]:
    from mc_diamond.cli import main
    monkeypatch.setattr(sys, "argv", ["mc-diamond", *args])
    status = main()
    return status, json.loads(capsys.readouterr().out.splitlines()[-1])


def test_benchmark_budget_and_freeze_pin_the_main_run(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from mc_diamond.experiment import verify_lock
    config = setup(tmp_path, monkeypatch)
    status, last = cli(monkeypatch, capsys, "benchmark", "--config", str(config), "--output", str(tmp_path / "bench"))
    summary = json.loads((tmp_path / "bench" / "summary.json").read_text())
    assert status == 0 and summary["phase"] == "completed" and summary["benchmark"] and summary["main_training_lock"] is None
    assert summary["local"]["decisions"] == 128 and summary["full"]["decisions"] == 80
    assert all("seconds" in update for update in summary["local"]["updates"] + summary["full"]["updates"])

    status, last = cli(monkeypatch, capsys, "budget", "--config", str(config))
    report = json.loads((tmp_path / "budget.json").read_text())
    assert status == 0 and last["type"] == "budget" and report["feasible"]
    rate = report["throughput"]
    # PLAN §11.2: H = 15,000/q_local + 14,744/q_full,PPO + H_warm (plus the measured fixed overhead), no double count.
    assert report["training_hours"] == pytest.approx(15000 / rate["local_decisions_per_hour"] + 14744 / rate[
        "full_ppo_decisions_per_hour"] + rate["warmup_hours"] + rate["overhead_hours"])
    assert report["chosen"] == report["options"][0] and report["chosen"]["scale"] == "core"
    api = report["api"]
    assert api["jev_usd_per_request"] == pytest.approx(.0003) and api["spent_usd"] == pytest.approx(.0024)
    assert report["selector_seconds"]["J"] == pytest.approx(.6) and report["selector_seconds"]["S"] == 0
    # 36,000 ticks at the mock's 20 ticks a decision: 1,800 Jev decisions; the mock C4 never plans, so F adds nothing.
    assert api["per_run_usd"]["F"] == api["per_run_usd"]["J"] == pytest.approx(1800 * .0003)

    (tmp_path / "audit.jsonl").write_text(json.dumps({"type": "information_summary", "data": {"information_verified": True}}) + "\n")
    status, last = cli(monkeypatch, capsys, "freeze-experiment", "--config", str(config))
    lock = json.loads((tmp_path / "experiment_lock.json").read_text())
    assert status == 0 and last["type"] == "experiment_locked" and lock["train_seed"] == 11 and lock["group"] == "B"
    assert lock["evaluation"]["checkpoint_candidates"] == 3 and lock["unverified"] == ["Generalisation beyond the fixed world"]
    assert lock["budget"]["training_hours"] == report["training_hours"] and lock["rules_sha256"]["s_rule_selector"]
    assert lock["jev"]["seed"] == 7 and lock["f_planner"]["model"] == "deepseek/deepseek-v4.1-flash-1017"  # the configured runs
    # The main mix: 1,000 each first, G4 to 6,000 and the free 6,000 at the slowest measured task.
    assert sorted(row["main_share"] for row in rate["local_by_task"].values()) in ([1000, 1000, 6000, 7000], [1000, 1000, 1000, 12000])
    assert verify_lock(tmp_path / "experiment_lock.json", tmp_path / "curriculum.yaml")
    status, last = cli(monkeypatch, capsys, "freeze-experiment", "--config", str(config))
    assert status == 2  # never overwritten
    g1 = tmp_path / "G1.yaml"
    g1.write_text(g1.read_text() + "rpc_timeout_seconds: 6.0\n")
    with pytest.raises(ValueError, match="tasks_sha256"):
        verify_lock(tmp_path / "experiment_lock.json", tmp_path / "curriculum.yaml")


def test_freeze_refuses_a_scale_other_than_the_budgets_and_a_failed_audit(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    config = setup(tmp_path, monkeypatch)
    (tmp_path / "budget.json").write_text(json.dumps({"feasible": True, "chosen": {"scale": "core", "checkpoints": 3}}))
    (tmp_path / "evaluation.yaml").write_text(yaml.safe_dump({"episodes": {"C4": "C4.yaml", "G4": "G4.yaml"}, "scale": "reduced",
        "evaluation_seeds": [21001, 21002, 21003, 21004, 21005], "g4_seeds": [21101, 21102, 21103]}))
    assert cli(monkeypatch, capsys, "freeze-experiment", "--config", str(config))[0] == 2
    (tmp_path / "budget.json").write_text(json.dumps({"feasible": False, "chosen": {"scale": "reduced", "checkpoints": 2}}))
    assert cli(monkeypatch, capsys, "freeze-experiment", "--config", str(config))[0] == 2
    assert not (tmp_path / "experiment_lock.json").exists()


def test_train_runs_under_a_matching_lock_and_refuses_drift(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from mc_diamond.experiment import current_state, sha
    setup(tmp_path, monkeypatch)
    small = tmp_path / "benchmark.yaml"  # any curriculum the lock pins
    lock = tmp_path / "lock.json"
    lock.write_text(json.dumps({"curriculum": str(small), "state": current_state(small)}))
    status, last = cli(monkeypatch, capsys, "train", "--config", str(small), "--lock", str(lock), "--output", str(tmp_path / "run"))
    summary = json.loads((tmp_path / "run" / "summary.json").read_text())
    assert status == 0 and summary["main_training_lock"] == sha(lock) and not summary["benchmark"]
    (tmp_path / "C4.yaml").write_text((tmp_path / "C4.yaml").read_text() + "rpc_timeout_seconds: 6.0\n")
    status, last = cli(monkeypatch, capsys, "train", "--config", str(small), "--lock", str(lock), "--output", str(tmp_path / "again"))
    assert status == 2 and "lock mismatch: tasks_sha256" in last["data"]["error"] and not (tmp_path / "again").exists()
    status, last = cli(monkeypatch, capsys, "train", "--config", str(tmp_path / "curriculum.yaml"), "--lock", str(lock),
                       "--output", str(tmp_path / "other"))
    assert status == 2 and "another curriculum" in last["data"]["error"]
