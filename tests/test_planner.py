"""T09: public planner smoke and the shared provider boundary; games/providers are explicit fixtures."""

import json
import runpy
import subprocess
from pathlib import Path
from typing import Any

import yaml
import pytest


def test_smoke_planner_executes_regenerated_goal_and_reports_its_source(tmp_path: Path) -> None:
    config = yaml.safe_load(Path("configs/model_smoke.yaml").read_text())
    config.pop("model")
    config["fixture"] = str(Path("fixtures/model_episode.json").resolve())
    config["planner"] = {"backend": "scripted", "outputs": ["invalid", '{"kind":"collect","target":"oak_log","quantity":1}']}
    path = tmp_path / "planner.yaml"
    path.write_text(yaml.safe_dump(config))
    run = subprocess.run(["mc-diamond", "smoke-planner", "--config", str(path)], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    rows: list[dict[str, Any]] = [json.loads(line) for line in run.stdout.splitlines()]
    summary = next(row["data"] for row in rows if row["type"] == "summary")
    assert summary["goal_completed"] and summary["progress_by_source"] == {"regenerated": {"acquired:oak_log": 1}}
    assert (summary["planner_initial_errors"], summary["planner_regeneration_requests"], summary["rule_recoveries"]) == (1, 1, 0)
    assert summary["macro_steps"][0]["goal_source"] == "regenerated"


def test_documented_pilot_command_defaults_to_the_fixed_local_7b(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from mc_diamond.cli import main

    loaded: list[str] = []

    def load(config: Any, path: Path, emit: Any, jev: Any = None) -> Any:
        loaded.append(config.backend)
        return lambda *_: '{"kind":"collect","target":"oak_log","quantity":1}'

    monkeypatch.setattr("mc_diamond.planner.load_planner", load)
    monkeypatch.setattr("sys.argv", ["mc-diamond", "smoke-planner", "--config", "configs/pilot.yaml"])
    assert main() == 0
    assert loaded == ["local_7b"]
    rows = [json.loads(s) for s in capsys.readouterr().out.splitlines()]
    summary = next(row["data"] for row in rows if row["type"] == "summary")
    assert summary["planner_model"] == "Qwen/Qwen2.5-7B-Instruct" and summary["goal_completed"]


def test_deepseek_uses_common_prompt_regenerates_once_and_ledgers_every_request_with_jev(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from mc_diamond.cli import main

    requests: list[dict[str, Any]] = []
    replies = iter(["not JSON", '{"kind":"collect","target":"oak_log","quantity":1}'])

    def http(key: str, timeout: float) -> Any:
        assert key == "test-secret-never-log"

        def post(url: str, body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
            assert url == "https://openrouter.ai/api/v1/chat/completions" and body is not None
            requests.append(body)
            return 200, {"model": "deepseek/deepseek-v4.1-flash-1017", "provider": "Mock", "id": "gen-1",
                         "choices": [{"message": {"content": next(replies)}}],
                         "usage": {"prompt_tokens": 50, "completion_tokens": 20, "cost": 0.0005}}
        return post

    monkeypatch.setattr("mc_diamond.jev.http", http)
    monkeypatch.setattr("mc_diamond.jev.shared_ledger_path", lambda: tmp_path / "ledger.jsonl")
    monkeypatch.setenv("JEV_API_KEY", "test-secret-never-log")
    config = yaml.safe_load(Path("configs/model_smoke.yaml").read_text())
    config.pop("model")
    config["fixture"] = str(Path("fixtures/model_episode.json").resolve())
    config["planner"] = {"backend": "deepseek"}
    config["jev"] = {"ledger": str(tmp_path / "ledger.jsonl")}
    path = tmp_path / "planner.yaml"
    path.write_text(yaml.safe_dump(config))
    monkeypatch.setattr("sys.argv", ["mc-diamond", "smoke-planner", "--config", str(path)])
    assert main() == 0
    output = capsys.readouterr().out
    assert "test-secret-never-log" not in output
    summary = next(json.loads(s)["data"] for s in output.splitlines() if json.loads(s)["type"] == "summary")
    assert summary["planner_model"] == "deepseek/deepseek-v4.1-flash-1017"
    assert summary["progress_by_source"]["regenerated"]["acquired:oak_log"] == 1
    assert len(requests) == 2 and requests[0]["messages"][0] == requests[1]["messages"][0]
    assert all(r["reasoning"] == {"enabled": False} and r["temperature"] == 0 and r["max_tokens"] == 256 for r in requests)
    assert all(r["provider"] == {"max_price": {"prompt": "0.30", "completion": "2.50", "request": "0"},
                                "require_parameters": True} for r in requests)
    initial = json.loads(requests[0]["messages"][1]["content"])
    retry = json.loads(requests[1]["messages"][1]["content"])
    assert initial["feedback"] is None and "invalid_json" in retry["feedback"]
    assert "candidates" not in initial and "seed" not in initial and "knowledge" in initial
    rows = [json.loads(line) for line in (tmp_path / "ledger.jsonl").read_text().splitlines()]
    assert [(r["context"], r["provider"], r["cost_usd"]) for r in rows[1::2]] == [("f_planner", "Mock", 0.0005)] * 2
    assert [r["reserved_usd"] for r in rows[::2]] == [.3152128, .3152128]
    assert [r["request_id"] for r in rows[::2]] == [r["request_id"] for r in rows[1::2]]


@pytest.mark.parametrize("condition", ["missing_key", "budget", "near_cap", "access", "request_error", "bad_schema", "bad_model", "secret_reply"])
def test_deepseek_failures_are_ledgered_and_do_not_become_goal_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, condition: str,
) -> None:
    from mc_diamond.goals import Planning
    from mc_diamond.planner import DeepSeekPlanner
    from mc_diamond.rpc import EpisodeError
    from mc_diamond.schema import DeepSeekPlannerConfig, Goal, JevConfig, Observation

    settings = DeepSeekPlannerConfig(backend="deepseek")
    ledger = tmp_path / "ledger.jsonl"
    earlier_costs = {"budget": 10.0, "near_cap": 9.9985}
    if condition in earlier_costs:
        ledger.write_text(json.dumps({"context": "earlier", "cost_usd": earlier_costs[condition]}) + "\n")
    monkeypatch.setenv("JEV_API_KEY", "secret-sentinel")
    if condition == "missing_key":
        monkeypatch.delenv("JEV_API_KEY")
        monkeypatch.setattr("mc_diamond.jev.KEY_FILE", tmp_path / "absent.env")
    reports: list[dict[str, Any]] = []
    attempts: list[object] = []

    def post(url: str, body: dict[str, Any] | None) -> tuple[int, Any]:
        attempts.append(body)
        if condition == "access":
            return 402, {"error": {"message": "credit secret-sentinel"}}
        if condition == "request_error":
            return 422, {"error": {"message": "secret-sentinel"}}
        if condition == "bad_schema":
            return 200, []
        return 200, {"model": "wrong" if condition == "bad_model" else settings.model,
                     "choices": [{"message": {"content": "secret-sentinel"}}],
                     "usage": {"cost": .0024} if condition == "near_cap" else {"prompt_tokens": 1, "completion_tokens": 1}}

    observation = Observation.model_validate(json.loads(Path("fixtures/model_episode.json").read_text())["initial"])
    task = Goal(goal_id="wood", kind="collect", target="oak_log", quantity=1)
    jev = JevConfig(ledger=str(ledger))
    if condition == "missing_key":
        with pytest.raises(EpisodeError) as error:
            DeepSeekPlanner(settings, jev, lambda kind, report: None, post)
        assert error.value.error.code == "permission_denied" and not ledger.exists()
        return
    ask = DeepSeekPlanner(settings, jev, lambda kind, report: reports.append(report), post)
    plan = Planning(task, settings, ask)
    if condition == "secret_reply":
        # Secret text is redacted BEFORE it reaches goal decisions or provider logs.
        assert ask(observation, task, None, []) == "[REDACTED]"
    else:
        with pytest.raises(EpisodeError) as error:
            plan.decide(observation, "episode_start", [])
        assert "secret-sentinel" not in str(error.value)
        expected = {"budget": "budget_exceeded", "near_cap": "budget_exceeded", "access": "planner_unavailable"}.get(
            condition, "planner_error")
        assert error.value.error.code == expected
        assert plan.counts["rule_recoveries"] == 0 and plan.counts["planner_regeneration_requests"] == 0
    assert "secret-sentinel" not in json.dumps(reports) + ledger.read_text()
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    if condition in earlier_costs:
        assert not attempts and len(rows) == 1
    else:
        reservation, receipt = rows
        assert len(attempts) == 1 and reservation["request_id"] == receipt["request_id"]
        assert receipt["context"] == "f_planner" and receipt["cost_usd"] is None


@pytest.mark.parametrize("earlier", [{"cost_usd": 9.7}, {"cost_usd": .17, "context": "issue-17-deepseek"}])
def test_deepseek_replay_reserves_against_both_caps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                   earlier: dict[str, Any]) -> None:
    from mc_diamond import jev
    from mc_diamond.rpc import EpisodeError
    from mc_diamond.schema import Goal, JevConfig, Observation

    ledger = tmp_path / ".local/share/mc-diamond/jev_ledger.jsonl"
    ledger.parent.mkdir(parents=True)
    original = json.dumps(earlier) + "\n"
    ledger.write_text(original)
    ledger_type = jev.Ledger
    monkeypatch.setattr(jev, "Ledger", lambda config: ledger_type(JevConfig(ledger=str(ledger))))
    monkeypatch.setattr(jev, "shared_ledger_path", lambda: ledger)
    monkeypatch.setenv("JEV_API_KEY", "test-only-key")
    model = "deepseek/deepseek-v4.1-flash-1017"
    monkeypatch.setattr("mc_diamond.jev.http", lambda *_: lambda *_: (200, {"model": model, "usage": {"cost": .0024}}))

    ask = runpy.run_path("tools/replay_planner_states.py")["remote_ask"](model, True, lambda *_: None)
    observation = Observation.model_validate(json.loads(Path("fixtures/model_episode.json").read_text())["initial"])
    goal = Goal(goal_id="wood", kind="collect", target="oak_log", quantity=1)
    with pytest.raises(EpisodeError) as error:
        ask(observation, goal, None, [])
    assert error.value.error.code == "budget_exceeded" and ledger.read_text() == original


@pytest.mark.parametrize("reply", ['{"kind":"collect","target":{}}', '{"kind":[],"target":"oak_log"}',
                                  '{"kind":"explore","target":"space","direction":[]}'])
def test_malformed_goal_fields_reach_common_recovery_instead_of_crashing(reply: str) -> None:
    from mc_diamond.goals import Planning
    from mc_diamond.schema import Goal, Observation, PlannerConfig
    state = Observation.model_validate(json.loads(Path("fixtures/model_episode.json").read_text())["initial"])
    task = Goal(goal_id="wood", kind="collect", target="oak_log", quantity=1)
    goal, decision = Planning(task, PlannerConfig(backend="scripted", outputs=[reply, reply])).decide(state, "episode_start", [])
    assert goal.source == "rule_recovery"
    assert isinstance(decision["requests"], list) and len(decision["requests"]) == 2


def test_common_prompt_uses_only_validated_bounded_observation_and_rejects_injected_fields() -> None:
    from mc_diamond.planner import messages
    from mc_diamond.schema import Goal, Observation
    observation = Observation.model_validate(json.loads(Path("fixtures/model_episode.json").read_text())["initial"])
    task = Goal(goal_id="wood", kind="collect", target="oak_log", quantity=1)
    first = messages(observation, task, None, [])
    changed = observation.model_copy(update={"episode_id": "different-admin-reset-id", "attempt_id": "other"})
    assert messages(changed, task, None, []) == first
    assert messages(observation.model_copy(update={"seed": 123}), task, None, []) == first
    with pytest.raises(ValueError):
        Observation.model_validate({**observation.model_dump(), "seed": 123})


def test_local_inference_error_preserves_jsonl_failure_and_common_episode_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from types import SimpleNamespace
    torch = pytest.importorskip("torch")
    from mc_diamond.cli import main
    from mc_diamond.episode import emit
    from mc_diamond.planner import LocalPlanner
    from mc_diamond.schema import LocalPlannerConfig

    def generate(**kwargs: Any) -> None:
        raise RuntimeError("CUDA out of memory")

    ask = LocalPlanner.__new__(LocalPlanner)
    ask.config, ask.emit = LocalPlannerConfig(backend="local_7b"), emit
    ask.model = SimpleNamespace(device="cpu", generate=generate)
    ask.tokenizer = SimpleNamespace(eos_token_id=0, apply_chat_template=lambda *a, **kw: SimpleNamespace(
        to=lambda device: {"input_ids": torch.tensor([[1]])}))
    monkeypatch.setattr("mc_diamond.planner.load_planner", lambda *args: ask)
    config = yaml.safe_load(Path("configs/planner_smoke.yaml").read_text())
    config["fixture"] = str(Path("fixtures/model_episode.json").resolve())
    path = tmp_path / "planner.yaml"
    path.write_text(yaml.safe_dump(config))
    monkeypatch.setattr("sys.argv", ["mc-diamond", "smoke-planner", "--config", str(path)])
    assert main() == 1
    rows = [json.loads(s) for s in capsys.readouterr().out.splitlines()]
    report = next(row["data"] for row in rows if row["type"] == "planner_call")
    summary = next(row["data"] for row in rows if row["type"] == "summary")
    assert report["error"] == "inference_failed" and report["latency_seconds"] >= 0
    assert summary["error"]["code"] == "planner_error" and summary["rule_recoveries"] == 0


def test_local_context_overflow_fails_loudly_with_its_token_count_and_summary_omissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """#44: an over-long input is never truncated; the call record keeps its tokens and what the summary left out."""
    from types import SimpleNamespace
    torch = pytest.importorskip("torch")
    from mc_diamond.cli import main
    from mc_diamond.episode import emit
    from mc_diamond.planner import LocalPlanner
    from mc_diamond.schema import LocalPlannerConfig

    def generate(**kwargs: Any) -> None:
        raise AssertionError("an over-long input must never reach generation")

    ask = LocalPlanner.__new__(LocalPlanner)
    ask.config, ask.emit = LocalPlannerConfig(backend="local_7b"), emit
    ask.model = SimpleNamespace(device="cpu", generate=generate)
    ask.tokenizer = SimpleNamespace(eos_token_id=0, apply_chat_template=lambda *a, **kw: SimpleNamespace(
        to=lambda device: {"input_ids": torch.ones((1, 8000), dtype=torch.long)}))
    monkeypatch.setattr("mc_diamond.planner.load_planner", lambda *args: ask)
    config = yaml.safe_load(Path("configs/planner_smoke.yaml").read_text())
    fixture = json.loads(Path("fixtures/model_episode.json").read_text())
    fixture["initial"]["observed_map"] += [{"block": "stone", "position": [float(x), 63.0, float(z)], "support": True}
                                           for x in range(-10, 10) for z in range(-10, 10)]
    (tmp_path / "fixture.json").write_text(json.dumps(fixture))
    config["fixture"] = str(tmp_path / "fixture.json")
    path = tmp_path / "planner.yaml"
    path.write_text(yaml.safe_dump(config))
    monkeypatch.setattr("sys.argv", ["mc-diamond", "smoke-planner", "--config", str(path)])
    assert main() == 1
    rows = [json.loads(s) for s in capsys.readouterr().out.splitlines()]
    report = next(row["data"] for row in rows if row["type"] == "planner_call")
    assert (report["error"], report["input_tokens"]) == ("context_exceeded", 8000)
    memory = report["memory"]
    assert memory["shown"] == 256 and memory["cells"] > 400 and memory["omitted"]["stone"] > 0
    assert sum(memory["omitted"].values()) == memory["cells"] - memory["shown"]


def _fixture_state() -> Any:
    from mc_diamond.schema import Observation
    return Observation.model_validate(json.loads(Path("fixtures/model_episode.json").read_text())["initial"])


def test_knowledge_lists_the_task_chain_raw_first_with_held_counts_and_no_world_coordinates() -> None:
    from mc_diamond.knowledge import lookup
    from mc_diamond.schema import Goal
    state = _fixture_state()  # empty inventory, an observed oak_log
    task = Goal(goal_id="c4", kind="mine_diamond", target="diamond", quantity=1)
    entries = lookup(state, task, [], None)
    items = [e["item"] for e in entries]
    assert items[0] == "oak_log" and items[-1] == "diamond" and len(items) == len(set(items))
    order = {item: i for i, item in enumerate(items)}
    for before, after in [("oak_planks", "wooden_pickaxe"), ("wooden_pickaxe", "cobblestone"), ("cobblestone", "stone_pickaxe"),
                          ("stone_pickaxe", "iron_ore"), ("furnace", "iron_ingot"), ("iron_ingot", "iron_pickaxe")]:
        assert order[before] < order[after]
    assert all(e["held"] == 0 for e in entries)
    pick = next(e for e in entries if e["item"] == "wooden_pickaxe")
    assert pick["needs"] == {"oak_planks": 3, "stick": 2} and pick["needs_crafting_table"]
    fields = {"item", "held", "obtain", "makes", "needs", "needs_crafting_table", "tool", "facility"}
    assert all(set(entry) <= fields for entry in entries)  # game rules and carried counts only, never cells


def test_knowledge_does_not_expand_what_is_already_held() -> None:
    from mc_diamond.knowledge import lookup
    from mc_diamond.schema import Goal
    state = _fixture_state().model_copy(update={"inventory": {"iron_pickaxe": 1, "birch_log": 2}})
    task = Goal(goal_id="c4", kind="mine_diamond", target="diamond", quantity=1)
    assert [(e["item"], e["held"]) for e in lookup(state, task, [], None)] == [("iron_pickaxe", 1), ("diamond", 0)]
    wood = Goal(goal_id="c4", kind="craft", target="wooden_pickaxe", quantity=1)
    assert next(e for e in lookup(state, wood, [], None) if e["item"] == "wooden_pickaxe")["needs"]["birch_planks"] == 3


def test_planner_input_carries_recent_goals_knowledge_and_ingredient_feedback() -> None:
    from mc_diamond.goals import Planning
    from mc_diamond.planner import messages
    from mc_diamond.schema import Goal, GoalOutcome
    state = _fixture_state()
    task = Goal(goal_id="c4", kind="mine_diamond", target="diamond", quantity=1)
    failed = GoalOutcome(goal_id="c4:1", source="planner", kind="collect", target="oak_log", start_tick=0, end_tick=40,
                         planner_retries=0, macros=3, failures=3, failure_reasons={"no_path": 3}, completed=False,
                         end_reason="consecutive_failures", direct={})
    seen: list[tuple[Any, ...]] = []
    replies = iter(['{"kind":"craft","target":"stone_pickaxe","quantity":1}', '{"kind":"collect","target":"oak_log","quantity":2}'])

    def ask(observation: Any, goal: Any, feedback: Any, recent: Any) -> str:
        seen.append((feedback, list(recent)))
        return next(replies)

    goal, _ = Planning(task, None, ask).decide(state, "consecutive_failures", [failed])
    assert goal.source == "regenerated" and seen[1][1] == [failed]
    assert "missing cobblestone 3 (needs 3, held 0), stick 2 (needs 2, held 0)" in seen[1][0]
    assert seen[1][0].endswith("Nothing new is craftable from carried items now")  # empty inventory
    payload = json.loads(messages(state, task, seen[1][0], [failed])[1]["content"])
    assert payload["recent_goals"] == [{"kind": "collect", "target": "oak_log", "source": "planner", "completed": False,
        "end_reason": "consecutive_failures", "macros": 3, "failures": 3, "failure_reasons": {"no_path": 3}, "direct": {}}]
    assert [e["item"] for e in payload["knowledge"]][-1] == "diamond"


def test_feedback_knowledge_and_executor_name_the_same_wood() -> None:
    from mc_diamond.goals import GoalError, validate
    from mc_diamond.knowledge import lookup
    from mc_diamond.schema import Goal
    state = _fixture_state().model_copy(update={"inventory": {"spruce_log": 1}})  # an oak_log is observed, spruce carried
    with pytest.raises(GoalError) as error:
        validate('{"kind":"craft","target":"stick","quantity":4}', state, "g", "planner")
    assert "missing spruce_planks 2 (needs 2, held 0)" in str(error.value)
    task = Goal(goal_id="c4", kind="mine_diamond", target="diamond", quantity=1)
    items = [e["item"] for e in lookup(state, task, [], str(error.value))]
    assert "spruce_planks" in items and "oak_planks" not in items


def test_planner_quantity_is_how_many_more_and_the_goal_keeps_the_total() -> None:
    from mc_diamond.goals import GoalError, validate
    state = _fixture_state().model_copy(update={"inventory": {"birch_planks": 4, "birch_log": 1}})
    goal = validate('{"kind":"craft","target":"birch_planks","quantity":4}', state, "g", "planner")
    assert goal.quantity == 8  # completion still counts the total, so held planks are no new success
    full = _fixture_state().model_copy(update={"inventory": {"birch_log": 16}})
    with pytest.raises(GoalError) as error:
        validate('{"kind":"collect","target":"birch_log","quantity":1}', full, "g", "planner")
    assert error.value.code == "invalid_format"
    assert "holding 16 birch_log" in str(error.value) and "no more birch_log can be requested" in str(error.value)


def test_regeneration_feedback_lists_what_is_craftable_now() -> None:
    from mc_diamond.goals import craftable
    def stock(inventory: dict[str, int]) -> Any:
        return _fixture_state().model_copy(update={"inventory": inventory})
    assert craftable(stock({"birch_log": 16})) == "Craftable now (not held yet): craft birch_planks"
    assert craftable(stock({"oak_planks": 8})) == "Craftable now (not held yet): craft crafting_table, craft stick"
    # held items and the capped planks drop out; the pickaxe needs a stick first
    assert craftable(stock({"oak_planks": 8, "oak_log": 3, "crafting_table": 1})) == "Craftable now (not held yet): craft stick"
    assert "craft wooden_pickaxe" in craftable(stock({"oak_planks": 3, "stick": 2, "crafting_table": 1}))
