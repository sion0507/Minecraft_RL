"""#17: the fixed planner states through the 7B with whichever `mc_diamond` is importable.

Run once with main 5f7e22c on PYTHONPATH (before) and once with this branch (after); same states, same script.
  build:  python tools/replay_planner_states.py build OUT.json ISSUE16_DIR [EXTRA_TRACE ...]
  dev:    python tools/replay_planner_states.py dev OUT.json TASK_STATES.json TRACE ...   (third-step development set)
  replay: python tools/replay_planner_states.py replay STATES.json OUT.json [--prompt=P.txt] [--increment]
  remote: python tools/replay_planner_states.py remote STATES.json OUT.json MODEL on|off [--prompt=P.txt] [--increment]
Rules: DECISIONS 2026-11-16 #17. Development diagnostic only; no training, no Astra call.
"""

import inspect
import json
import sys
from pathlib import Path
from typing import Any

from mc_diamond.initial_diagnostics import records

CONFIG = Path(__file__).resolve().parents[1] / "configs/initial_c4.yaml"
REPLAN = {"consecutive_failures", "goal_time_limit", "macro_limit"}
CONTEXT, CAP_USD, UNKNOWN_USD = "issue-17-deepseek", 0.50, 0.01  # DECISIONS #17 fourth step


def recent(trace: Path, tick: int) -> list[dict[str, Any]]:
    rows = records(trace)
    outcomes: list[dict[str, Any]] = next((r["data"]["goal_outcomes"] for r in rows if r["type"] == "summary"), [])
    return [o for o in outcomes if o["end_tick"] <= tick][-3:]


def from_trace(situation: str, trace: Path, decision: int, task: dict[str, Any]) -> dict[str, Any]:
    before: dict[str, Any] | None = None
    for row in records(trace):
        if row["type"] == "observation":
            before = row["data"]
        elif row["type"] == "goal_decision" and row["data"]["decision"] == decision and before is not None:
            return {"situation": situation, "source": f"{trace}#decision{decision}", "trigger": row["data"]["trigger"],
                    "observation": before, "task": task, "recent_goals": recent(trace, before["active_ticks"]),
                    "recorded_requests": row["data"]["requests"]}
    raise ValueError(f"{trace} has no goal decision {decision}")


def first_replan(traces: list[Path], task: dict[str, Any]) -> dict[str, Any]:
    for trace in traces:
        for row in records(trace):
            if row["type"] == "goal_decision" and row["data"]["trigger"] in REPLAN:
                return from_trace("replan", trace, row["data"]["decision"], task)
    return {"situation": "replan", "source": None, "missing": "no replan trigger in the given traces"}


def build(out: Path, issue16: Path, extra: list[Path]) -> None:
    planner = json.loads((issue16 / "initial/planner_states.json").read_text())
    action = {s["situation"]: s for s in json.loads((issue16 / "initial/action_states.json").read_text())}
    task = planner[0]["task"]
    states = [from_trace(s["situation"], issue16.parent.parent / s["source"].split("#")[0],
                         int(s["source"].split("#decision")[1]), task) for s in planner[:2]]
    states += [{"situation": name, "source": action[name]["source"], "trigger": "episode_start",
                "observation": action[name]["observation"], "task": task, "recent_goals": []}
               for name in ("iron", "descent", "exploration")]
    states.append(first_replan(extra, task))
    out.write_text(json.dumps(states))


def dev(out: Path, fixed: Path, traces: list[Path]) -> None:
    """Every goal decision of the traces, the first of each (inventory, trigger, previous goal) only (DECISIONS #17 third step)."""
    task = json.loads(fixed.read_text())[0]["task"]
    states, seen = [], set()
    for trace in traces:
        rows = records(trace)
        outcomes: list[dict[str, Any]] = next((r["data"]["goal_outcomes"] for r in rows if r["type"] == "summary"), [])
        before: dict[str, Any] | None = None
        for row in rows:
            if row["type"] == "observation":
                before = row["data"]
            elif row["type"] == "goal_decision" and before is not None:
                history = [o for o in outcomes if o["end_tick"] <= before["active_ticks"]][-3:]
                last = history[-1] if history else {}
                key = (tuple(sorted(before["inventory"].items())), row["data"]["trigger"],
                       last.get("kind"), last.get("target"), last.get("end_reason"))
                if key not in seen:
                    seen.add(key)
                    states.append({"situation": "dev", "source": f"{trace}#decision{row['data']['decision']}",
                                   "trigger": row["data"]["trigger"], "observation": before, "task": task,
                                   "recent_goals": history, "recorded_requests": row["data"]["requests"]})
    out.write_text(json.dumps(states))


def remote_ask(model: str, reasoning: bool, emit: Any) -> Any:
    """Same common messages/validation as the 7B; only the provider differs. Every request goes to the shared ledger."""
    import time
    from datetime import datetime, timezone

    from mc_diamond import jev, planner

    key = jev.api_key()
    assert key, "no OpenRouter key"
    ledger = Path("~/.local/share/mc-diamond/jev_ledger.jsonl").expanduser()
    post = jev.http(key, 180.0)
    emit("planner_loaded", {"backend": "openrouter", "model": model, "reasoning": reasoning, "temperature": 0,
                            "max_tokens": 8192, "prompt_sha256": planner.PROMPT_HASH})

    def spent() -> float:
        rows = [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
        return sum(r["cost_usd"] if r.get("cost_usd") is not None else UNKNOWN_USD for r in rows if r.get("context") == CONTEXT)

    def ask(observation: Any, task: Any, feedback: str | None, recent: Any) -> str:
        if spent() + UNKNOWN_USD > CAP_USD:
            raise SystemExit(f"{CONTEXT} cap US${CAP_USD} reached")
        prompt = planner.messages(observation, task, feedback, recent)
        started = time.monotonic()
        status, body = post("https://openrouter.ai/api/v1/chat/completions", {
            "model": model, "messages": prompt, "temperature": 0, "max_tokens": 8192,
            "reasoning": {"enabled": reasoning}, "usage": {"include": True}})
        usage = body.get("usage") or {}
        message = (body.get("choices") or [{}])[0].get("message") or {}
        row = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "context": CONTEXT, "status": status,
               "model": body.get("model", model), "provider": body.get("provider"), "id": body.get("id"),
               "input_tokens": usage.get("prompt_tokens"), "output_tokens": usage.get("completion_tokens"),
               "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
               "cost_usd": usage.get("cost"), "latency_seconds": round(time.monotonic() - started, 3)}
        with ledger.open("a") as handle:
            handle.write(json.dumps(row) + "\n")
        reply = message.get("content") or ""
        emit("planner_call", {**row, "regeneration": feedback is not None, "reply": reply,
                              "reasoning": message.get("reasoning"), "error": None if status == 200 else body.get("error")})
        return str(reply)

    return ask


def increment(ask: Any) -> Any:
    """Fifth step: the planner's collect/craft/smelt quantity means 'how many more'; the common boundary adds the held count."""
    from mc_diamond.goals import MAX_QUANTITY

    def wrapped(observation: Any, task: Any, feedback: str | None, recent: Any) -> str:
        reply = ask(observation, task, feedback, recent)
        try:
            goal = json.loads(reply)  # same strict parse as goals._parse; anything else reaches the validator unchanged
            if goal.get("kind") in MAX_QUANTITY and type(goal.get("quantity", 1)) is int:
                goal["quantity"] = goal.get("quantity", 1) + observation.inventory.get(goal.get("target"), 0)
                return json.dumps(goal)
        except (ValueError, AttributeError, TypeError):
            pass
        return str(reply)
    return wrapped


def replay(states_path: Path, out: Path, remote: tuple[str, bool] | None = None, prompt: Path | None = None,
           more: bool = False) -> None:
    import hashlib

    from mc_diamond import planner as planner_module
    from mc_diamond.goals import Planning
    from mc_diamond.initial_diagnostics import load
    from mc_diamond.schema import Goal, GoalOutcome, Observation

    if prompt:  # fourth-step 7B candidates: same code, only the fixed prompt text differs
        planner_module.PROMPT = prompt.read_text(encoding="utf-8").strip()
        planner_module.PROMPT_HASH = hashlib.sha256(planner_module.PROMPT.encode()).hexdigest()
    calls: list[dict[str, Any]] = []
    record = lambda kind, data: calls.append({"type": kind, **data})  # noqa: E731
    if remote:
        ask = remote_ask(*remote, record)
    else:
        config = load(CONFIG)
        assert config.planner is not None
        ask = planner_module.load_planner(config.planner, CONFIG, record, config.jev)
    if more:
        ask = increment(ask)
    takes_recent = len(inspect.signature(Planning.decide).parameters) > 3
    results = []
    for state in json.loads(states_path.read_text()):
        if state.get("source") is None:
            results.append(state)
            continue
        observation = Observation.model_validate(state["observation"])
        task = Goal.model_validate(state["task"])
        history = [GoalOutcome.model_validate(o) for o in state["recent_goals"]]
        planning = Planning(task, None, ask)
        start = len(calls)
        goal, decision = planning.decide(observation, state["trigger"], *([history] if takes_recent else []))
        args = (observation, task, None, history) if takes_recent else (observation, task, None)
        results.append({"situation": state["situation"], "source": state["source"], "trigger": state["trigger"],
                        "inventory": observation.inventory, "recent_goals": state["recent_goals"],
                        "prompt_sha256": planner_module.PROMPT_HASH, "messages": planner_module.messages(*args),
                        "requests": decision["requests"], "reason": decision.get("reason"),
                        "adopted": goal.model_dump(mode="json"), "adopted_source": goal.source,
                        "recorded_requests": state.get("recorded_requests"),
                        "knowledge": json.loads(planner_module.messages(*args)[1]["content"]).get("knowledge"),
                        "calls": [{k: c.get(k) for k in ("input_tokens", "output_tokens", "reasoning_tokens", "cost_usd",
                                                         "latency_seconds", "reasoning", "error")}
                                  for c in calls[start:] if c["type"] == "planner_call"]})
    out.write_text(json.dumps({"loaded": next(c for c in calls if c["type"] == "planner_loaded"), "states": results},
                              ensure_ascii=False, indent=1))


if __name__ == "__main__":
    if sys.argv[1] == "build":
        build(Path(sys.argv[2]), Path(sys.argv[3]), [Path(p) for p in sys.argv[4:]])
    elif sys.argv[1] == "dev":
        dev(Path(sys.argv[2]), Path(sys.argv[3]), [Path(p) for p in sys.argv[4:]])
    else:
        flags = [a for a in sys.argv if a.startswith("--")]
        args = [a for a in sys.argv if not a.startswith("--")]
        prompt = next((Path(f.removeprefix("--prompt=")) for f in flags if f.startswith("--prompt=")), None)
        remote = (args[4], args[5] == "on") if args[1] == "remote" else None
        replay(Path(args[2]), Path(args[3]), remote, prompt, "--increment" in flags)
