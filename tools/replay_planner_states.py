"""#17: the fixed planner states through the 7B with whichever `mc_diamond` is importable.

Run once with main 5f7e22c on PYTHONPATH (before) and once with this branch (after); same states, same script.
  build:  python tools/replay_planner_states.py build OUT.json ISSUE16_DIR [EXTRA_TRACE ...]
  dev:    python tools/replay_planner_states.py dev OUT.json TASK_STATES.json TRACE ...   (third-step development set)
  replay: python tools/replay_planner_states.py replay STATES.json OUT.json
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


def replay(states_path: Path, out: Path) -> None:
    from mc_diamond import planner as planner_module
    from mc_diamond.goals import Planning
    from mc_diamond.initial_diagnostics import load
    from mc_diamond.schema import Goal, GoalOutcome, Observation

    calls: list[dict[str, Any]] = []
    config = load(CONFIG)
    assert config.planner is not None
    ask = planner_module.load_planner(config.planner, CONFIG, lambda kind, data: calls.append({"type": kind, **data}))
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
                        "calls": [{k: c.get(k) for k in ("input_tokens", "output_tokens", "latency_seconds")}
                                  for c in calls[start:] if c["type"] == "planner_call"]})
    out.write_text(json.dumps({"loaded": next(c for c in calls if c["type"] == "planner_loaded"), "states": results},
                              ensure_ascii=False, indent=1))


if __name__ == "__main__":
    if sys.argv[1] == "build":
        build(Path(sys.argv[2]), Path(sys.argv[3]), [Path(p) for p in sys.argv[4:]])
    elif sys.argv[1] == "dev":
        dev(Path(sys.argv[2]), Path(sys.argv[3]), [Path(p) for p in sys.argv[4:]])
    else:
        replay(Path(sys.argv[2]), Path(sys.argv[3]))
