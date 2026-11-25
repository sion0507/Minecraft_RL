"""T15 (#16): pre-G4 and the initial A/J diagnostic (PLAN §7.2–7.3, §5.5–5.6 step 1).

Development diagnostics only: never final evaluation slots, never a training start, never a planner training trigger.
The six action states and six planner states are chosen by the fixed rules below before any A/J output on them is read.
Reward links are a replay of the shared reward and completion rules over the logged real events (same code as training).
"""

import gzip
import json
import math
import time
from collections import Counter, deque
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml

from . import jev
from .episode import emit, policy_candidates
from .evaluation import bridge_command, highest_stage
from .exp import run_one, write_json
from .goals import ActiveGoal, failed
from .navigation import PICKS, SAFE_BAND
from .planner import PROMPT_HASH, load_planner, messages
from .rewards import RewardLedger
from .rpc import EpisodeError, RpcSession
from .schema import Candidate, CandidateSet, Contract, EpisodeConfig, EpisodeSummary, Goal, GoalOutcome, JevConfig, Observation, StepResult
from .selectors import signature

TICK_COST = 1 / 1200  # main-training reward price per active tick, local and full (2026-11-15, CurriculumConfig.tick_cost)
ACTION_SITUATIONS = ["initial_resource", "crafting", "iron", "descent", "exploration", "retry"]
PLANNER_SITUATIONS = ["initial_resource", "crafting", "iron", "descent", "exploration", "replan"]
UNVERIFIED_WITHOUT_J = ["J_initial_diagnostic", "J_short_c4", *jev.UNVERIFIED_IF_UNAVAILABLE]


class InitialConfig(Contract):
    c4: str  # EpisodeConfig of the short C4 (bridge --budget-ticks, wall limit, planner, model, jev); relative to this file
    resets: dict[str, str]  # situation -> task EpisodeConfig whose reset state (task goal, saved candidates) is that state
    pre_g4: str | None = None  # a diagnose-g4 output folder: fallback traces for the crafting/retry states and links
    linkage: list[str] = []  # earlier real smoke traces (G2, production, descent, G4) replayed for reward links


def load(path: Path) -> EpisodeConfig:
    return EpisodeConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def records(path: Path) -> list[dict[str, Any]]:
    """A run_episode JSONL trace (plain or gzip); non-JSON lines (diagnostics) are skipped."""
    rows = []
    with (gzip.open if path.suffix == ".gz" else open)(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and "type" in row:
                rows.append(row)
    return rows


def decisions(rows: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Each decision with the exact policy inputs (observation, goal, saved candidates, recent failures) and its step."""
    failures: deque[str] = deque(maxlen=3)  # the same window run_episode gives selector S
    current: dict[str, Any] = {}
    index = 0
    for row in rows:
        kind, data = row["type"], row["data"]
        if kind == "observation":
            current = {"observation": data, "decision": None}
        elif kind == "goal_decision":
            current["decision"] = data
        elif kind in {"goal", "candidates", "selection"}:
            current[kind] = data
        elif kind == "step" and "candidates" in current:
            yield {**current, "index": index, "failures": list(failures), "step": data}
            index += 1
            saved = current["candidates"]["candidates"]
            chosen = next((c for c in saved if c["candidate_id"] == current.get("selection", {}).get("candidate_id")), None)
            step = StepResult.model_validate(data)
            if chosen and not step.cancelled and failed(step):
                failures.append(signature(Candidate.model_validate(chosen)))


def link_rewards(rows: list[dict[str, Any]], tick_cost: float = TICK_COST) -> dict[str, Any]:
    """Replay of event -> goal completion -> reward on a logged trace, with the shared GoalRegistry and RewardLedger.

    ponytail: replays planner/fixed-goal episodes only; a pilot `chain` trace (no replan between stages) is out of scope.
    """
    reset = next((r["data"] for r in rows if r["type"] == "reset"), None)
    if reset is None:
        return {"replayed": False, "reason": "no reset in trace"}
    ledger = RewardLedger(Observation.model_validate(reset), tick_cost=tick_cost)
    before = Observation.model_validate(reset)
    active: ActiveGoal | None = None
    completions, progress, unpaid_completions, paid_without_completion, skipped, total = [], [], 0, 0, 0, 0.0
    for row in rows:
        kind, data = row["type"], row["data"]
        if kind == "observation":
            before = Observation.model_validate(data)
        elif kind == "goal":
            goal = Goal.model_validate(data)
            if active is None or active.goal.goal_id != goal.goal_id:
                active = ActiveGoal(goal, before)
        elif kind == "step" and active is not None:
            step = StepResult.model_validate(data)
            trigger = active.record(step)  # every step counts for the goal, as in run_episode
            if step.actual_ticks <= 0:  # the ledger prices executed ticks only
                skipped += 1
                if trigger:
                    active = None
                continue
            meaning = (active.goal.kind.strip().lower(), active.goal.target.strip().lower())
            # Paid once by rule: local success once per task, full +0.5 once per goal meaning (at most 8 meanings).
            already = ledger.local_paid if ledger.objective == "local" else (
                meaning in ledger.completed_goals or len(ledger.completed_goals) >= 8)
            reward = ledger.compute(before, active.goal, step, goal_completed=active.done)
            total += reward.total
            paid = {k: v for k, v in reward.components.items() if v > 0}  # penalties (time, failure, death) are not pay
            if "progress" in paid:  # full: first direct log/table/pickaxes/furnace/iron ore/ingot/iron pickaxe
                progress.append({"events": [f"{e.kind}:{e.item}" for e in step.events if e.kind in {"acquired", "crafted", "smelted"}],
                                 "gain": paid["progress"], "active_ticks": step.observation.active_ticks})
            if active.done:
                linked = bool({"success", "goal"} & set(paid))
                payable = not step.invalid and step.observation.health > 0
                unpaid_completions += not linked and not already and payable
                completions.append({"goal_id": active.goal.goal_id, "kind": active.goal.kind, "target": active.goal.target,
                                    "source": active.goal.source, "active_ticks": step.observation.active_ticks,
                                    "events": [f"{e.kind}:{e.item}*{e.quantity}" for e in step.events
                                               if e.kind in {"acquired", "crafted", "smelted"} and e.item]
                                              + [f"safe_hold*{e.quantity}" for e in step.events if e.kind == "safe_hold"],
                                    "reward": reward.components, "linked": linked,
                                    "status": "paid" if linked else "already_paid_by_rule" if already
                                              else "not_payable" if not payable else "unpaid"})
            elif paid and set(paid) - {"progress", "discovery"}:
                paid_without_completion += 1
            if trigger:
                active = None
    return {"replayed": True, "objective": ledger.objective, "tick_cost": tick_cost, "completions": completions,
            "progress_paid": progress, "completions_without_reward": unpaid_completions, "rewards_without_completion": paid_without_completion,
            "steps_without_ticks": skipped, "reward_total": total}


def trace_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    offered: Counter[str] = Counter()
    chosen: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    modes: Counter[str] = Counter()
    sizes, ys, latency = [], [], 0.0
    mined: Counter[str] = Counter()
    distance = dig_ticks = cancelled = multi = 0.0
    seen_diamond = 0
    for d in decisions(rows):
        saved = [c for c, ok in zip(d["candidates"]["candidates"], d["candidates"]["mask"]) if ok]
        sizes.append(len(saved))
        multi += len(saved) > 1
        offered.update(c["action_kind"] for c in saved)
        pick = next((c for c in saved if c["candidate_id"] == d["selection"]["candidate_id"]), None)
        chosen[pick["action_kind"] if pick else d["selection"]["selector_mode"]] += 1
        modes[d["selection"]["selector_mode"]] += 1
        latency += d["selection"].get("latency_seconds") or 0.0
        step = d["step"]
        reasons[step["reason"]] += 1
        distance += step.get("distance_moved") or 0.0
        dig_ticks += step.get("dig_ticks") or 0
        cancelled += bool(step.get("cancelled"))
        mined.update(e["item"] for e in step["events"] if e["kind"] == "mined" and e.get("item"))
        ys.append(d["observation"]["position"][1])
        seen_diamond += any(c["block"] == "diamond_ore" and c.get("visible") for c in d["observation"]["observed_map"])
    n = len(sizes)
    return {"decisions": n, "offered": dict(offered), "chosen": dict(chosen), "selector_modes": dict(modes),
            "candidates_mean": sum(sizes) / n if n else None, "multi_candidate": int(multi),
            "single_candidate": sum(s == 1 for s in sizes), "no_candidate": sum(s == 0 for s in sizes),
            "step_reasons": dict(reasons), "cancelled": int(cancelled), "distance_moved": distance, "dig_ticks": int(dig_ticks),
            "mined": dict(mined), "y_min": min(ys, default=None), "y_max": max(ys, default=None),
            "decisions_with_visible_diamond": seen_diamond, "selection_latency_seconds": latency}


def goal_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """PLAN §5.1 goal sources and error numerators, the goal sequence and repeated unfinished goals of one run."""
    choices = [r["data"] for r in rows if r["type"] == "goal_decision"]
    calls = [r["data"] for r in rows if r["type"] == "planner_call"]
    summary: dict[str, Any] = next((r["data"] for r in rows if r["type"] == "summary"), {})
    outcomes = summary.get("goal_outcomes", [])
    initial = Counter(q["error"] for c in choices for q in c["requests"] if q["kind"] == "initial" and q["error"])
    regenerated = Counter(q["error"] for c in choices for q in c["requests"] if q["kind"] == "regeneration" and q["error"])
    repeats, streak = [], 1
    for previous, now in zip(outcomes, outcomes[1:]):
        same = (previous["kind"], previous["target"]) == (now["kind"], now["target"]) and not previous["completed"]
        streak = streak + 1 if same else 1
        if same and streak == 2:
            repeats.append(f"{now['kind']}:{now['target']}")
    return {"decisions": len(choices), "sources": dict(Counter(c["source"] for c in choices)),
            "initial_requests": sum(any(q["kind"] == "initial" for q in c["requests"]) for c in choices),
            "initial_errors": dict(initial), "regeneration_requests": sum(len(c["requests"]) > 1 for c in choices),
            "regeneration_errors": dict(regenerated), "rule_recoveries": sum(c["source"] == "rule_recovery" for c in choices),
            "triggers": dict(Counter(c["trigger"] for c in choices)),
            "sequence": [{k: o[k] for k in ("kind", "target", "source", "completed", "end_reason", "macros", "failures",
                                            "failure_reasons", "start_tick", "end_tick")} for o in outcomes],
            "repeated_unfinished": repeats,  # rule-recovery explore "completes", so planner repeats show below
            "repeated_planner_errors": {f"{error}: {reply}": n for (reply, error), n in Counter(
                (q["reply"].strip()[:120], q["error"]) for c in choices for q in c["requests"] if q["error"]).items() if n > 1},
            "planner_latency_seconds": sum(c.get("latency_seconds") or 0.0 for c in calls),
            "planner_input_tokens_max": max((c.get("input_tokens") or 0 for c in calls), default=0)}


def actor_hash(model: Any) -> dict[str, str]:
    """The actor is the public Choice head; critics are initialised at load (seeded) and never pick a candidate."""
    from .nanojev import parameter_hash
    return {"choice": parameter_hash(model.choice), "critics": parameter_hash(model.critics), "all": parameter_hash(model)}


def load_actor(config: EpisodeConfig, path: Path, output: Path) -> Any:
    import torch
    from .nanojev import NanoJevAdapter
    if config.model is None:
        raise ValueError("The initial actor needs a model checkpoint")
    torch.manual_seed(config.model.seed)  # the critic heads' initialisation, as the pilots do
    model = NanoJevAdapter.load((path.parent / config.model.checkpoint).resolve())
    model.save_heads(output / "initial-heads.safetensors")
    return model


def diagnose_g4(path: Path, output: Path) -> int:
    """PLAN §7.2: the initial actor on the fixed G4 snapshot, fixed goal, no 7B, two short runs; no diamond required."""
    config = load(path)
    if config.planner is not None or config.model is None:
        raise ValueError("Pre-G4 uses the fixed task goal (no planner) and the initial NanoJev actor")
    if config.backend == "rpc" and (config.goal.kind != "mine_diamond" or "G4" not in (config.command or [])):
        raise ValueError("Pre-G4 is the G4 snapshot with the fixed diamond goal")
    from .nanojev import NanoJevSelector
    output.mkdir(parents=True, exist_ok=False)
    model = load_actor(config, path, output)
    summary: dict[str, Any] = {"phase": "pretrain", "config": str(path), "mock": config.backend == "mock",
                               "diamond_required": False, "planner_calls": 0, "actor": {"initial": actor_hash(model)},
                               "episodes": []}
    for number in range(2):
        seed = config.model.seed + number
        row = run_one(config, path, output, f"pre-g4-{number + 1}", 1, NanoJevSelector(model, "sampling", seed))
        rows = records(Path(row["trace"]))
        summary["planner_calls"] += sum(r["type"] == "planner_call" for r in rows)
        summary["episodes"].append({"seed": seed, **row, "stats": trace_stats(rows), "rewards": link_rewards(rows)})
        write_json(output / "summary.json", summary)
    summary["actor"]["final"] = actor_hash(model)
    write_json(output / "summary.json", summary)
    emit("g4_pretrain_summary", summary)
    return 0 if all(e["valid"] for e in summary["episodes"]) else 1


def capture_reset(path: Path, situation: str) -> dict[str, Any]:
    """A task's reset state with its own task goal and saved candidates; nothing is executed."""
    config = load(path)
    goal = config.goal.model_copy(update={"goal_id": f"{config.goal.goal_id}:1"})
    with RpcSession(bridge_command(config, path), config.rpc_timeout_seconds) as session:
        observation = session.reset("initial-diagnostic", f"reset-{situation}")
    saved = policy_candidates(observation, goal, macros=True)
    return {"situation": situation, "source": f"reset:{path.name}", "observation": observation.model_dump(mode="json"),
            "goal": goal.model_dump(mode="json"), "candidates": saved.model_dump(mode="json"), "failures": []}


def pick_action_state(situation: str, traces: list[Path]) -> dict[str, Any]:
    """First decision with at least two offered candidates matching the situation, in the fixed trace order."""
    for trace in traces:
        for d in decisions(records(trace)):
            if sum(d["candidates"]["mask"]) < 2:
                continue
            if (situation == "crafting" and d["goal"]["kind"] == "craft") or (situation == "retry" and d["failures"]):
                return {"situation": situation, "source": f"{trace}#{d['index']}", **{
                    k: d[k] for k in ("observation", "goal", "candidates", "failures")}}
    return {"situation": situation, "source": None, "missing": "not reached in the diagnostic traces"}


def planner_situation(observation: Observation, trigger: str) -> str | None:
    stock, y = observation.inventory, math.floor(observation.position[1])
    if trigger == "episode_start":
        return "initial_resource"
    if trigger in {"consecutive_failures", "goal_time_limit", "macro_limit"}:
        return "replan"
    if stock.get("iron_pickaxe"):
        return "exploration" if SAFE_BAND[0] <= y <= SAFE_BAND[1] else "descent"
    if any(stock.get(p) for p in PICKS):
        return "iron"
    if any(name.endswith(("_log", "_planks")) and n for name, n in stock.items()):
        return "crafting"
    return None


def pick_planner_states(traces: list[Path], task: Goal) -> list[dict[str, Any]]:
    """Goal-decision boundaries: the allowed observation with its memory, the trigger and the previous goal's outcome."""
    found: dict[str, dict[str, Any]] = {}
    for trace in traces:
        rows = records(trace)
        before: dict[str, Any] | None = None
        outcomes: list[dict[str, Any]] = next((r["data"]["goal_outcomes"] for r in rows if r["type"] == "summary"), [])
        for row in rows:
            if row["type"] == "observation":
                before = row["data"]
            elif row["type"] == "goal_decision" and before is not None:
                data, observation = row["data"], Observation.model_validate(before)
                situation = planner_situation(observation, data["trigger"])
                if situation and situation not in found:
                    recent = [o for o in outcomes if o["end_tick"] <= observation.active_ticks][-3:]
                    previous = recent[-1:]
                    found[situation] = {"situation": situation, "source": f"{trace}#decision{data['decision']}",
                                        "trigger": data["trigger"], "observation": before, "task": task.model_dump(mode="json"),
                                        "previous_goal": previous[0] if previous else None, "prompt_sha256": PROMPT_HASH,
                                        "recent_goals": recent,
                                        "messages": messages(observation, task, None, [GoalOutcome.model_validate(o) for o in recent]),
                                        "requests": data["requests"],
                                        "adopted": data["goal"], "adopted_source": data["source"]}
    return [found.get(s, {"situation": s, "source": None, "missing": "not reached in the short C4 traces"})
            for s in PLANNER_SITUATIONS]


def diagnose_initial(path: Path, output: Path, groups: set[str]) -> int:
    """PLAN §7.3: A/J short C4 (same snapshot, planner, candidates), the six saved action states, the six planner states
    for #17 and reward links. A Jev access failure leaves J unrun and recorded; A still runs."""
    if not groups or not groups <= {"A", "J"}:
        raise ValueError("diagnose-initial runs groups A and/or J")
    settings = InitialConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    c4_path = (path.parent / settings.c4).resolve()
    c4 = load(c4_path)
    if c4.planner is None or c4.model is None or ("J" in groups and c4.jev is None):
        raise ValueError("The short C4 needs the common planner, the initial actor and (for J) the Jev settings")
    from .nanojev import NanoJevSelector
    output.mkdir(parents=True, exist_ok=False)
    model = load_actor(c4, c4_path, output)
    summary: dict[str, Any] = {"config": str(path), "mock": c4.backend == "mock", "actor": {"initial": actor_hash(model)},
                               "groups": {}, "unverified": [], "development_diagnostic": True}

    def save() -> None:
        write_json(output / "summary.json", summary)
    resets = [capture_reset((path.parent / settings.resets[s]).resolve(), s) if s in settings.resets else None
                     for s in ACTION_SITUATIONS]  # resets first: chosen before any A/J output exists
    settings_jev = (c4.jev or JevConfig()).model_copy(update={"mode": "sampling"})
    ledger = jev.Ledger(settings_jev)
    spent_before = ledger.totals()
    key = jev.api_key() if "J" in groups else None
    post = jev.paid_http(key, settings_jev.timeout_seconds, ledger) if key else None
    planner = load_planner(c4.planner, c4_path, emit)
    traces: list[Path] = []
    jev_ok = False
    for group in ("A", "J"):
        if group not in groups:
            continue
        if group == "J" and post is None:
            summary["groups"]["J"] = {"status": "missing_key", "detail": f"JEV_API_KEY not set and not in {jev.KEY_FILE}"}
            continue
        select = (NanoJevSelector(model, "sampling", c4.model.seed) if group == "A" else
                  jev.JevSelector(settings_jev, post, ledger, key=key, context="initial-diagnostic-c4"))  # type: ignore[arg-type]
        row = run_one(c4, c4_path, output, f"c4-{group}", 1, select, planner=planner)
        rows = records(Path(row["trace"]))
        final = next((EpisodeSummary.model_validate(r["data"]) for r in rows if r["type"] == "summary"), None)
        status = ("jev_unavailable" if row["error_code"] == "jev_unavailable" else "error" if row["error_code"] else "run")
        summary["groups"][group] = {
            "status": status, **row, "highest_stage": highest_stage(final) if final else 0, "stats": trace_stats(rows),
            "goals": goal_stats(rows), "rewards": link_rewards(rows),
            "cost_usd": sum((r["data"].get("usage") or {}).get("cost_usd", 0) for r in rows if r["type"] == "selection"),
            "fallbacks": getattr(select, "fallbacks", 0)}
        if status != "jev_unavailable":
            traces.append(Path(row["trace"]))
        jev_ok |= group == "J" and status == "run"
        save()
    if "J" in groups and not jev_ok:
        summary["unverified"] = UNVERIFIED_WITHOUT_J
    pre_g4 = [Path(e["trace"]) for e in json.loads(((path.parent / settings.pre_g4) / "summary.json").read_text())["episodes"]
              ] if settings.pre_g4 else []
    action_states: list[dict[str, Any]] = [state or pick_action_state(s, traces + pre_g4) for s, state in zip(ACTION_SITUATIONS, resets)]
    jev_select = jev.JevSelector(settings_jev, post, ledger, key=key, context="initial-diagnostic-states") if jev_ok else None  # type: ignore[arg-type]
    for state in action_states:
        if state["source"] is None:
            continue
        observation, goal = Observation.model_validate(state["observation"]), Goal.model_validate(state["goal"])
        saved = CandidateSet.model_validate(state["candidates"])
        a = NanoJevSelector(model, "argmax", c4.model.seed)(observation, goal, saved, tuple(state["failures"]))
        state["A"] = {"argmax": a.candidate_id, "probabilities": a.probabilities, "values": a.values}
        if jev_select is not None:
            started = time.monotonic()
            try:
                j = jev_select(observation, goal, saved, tuple(state["failures"]))
                state["J"] = {"chosen": j.candidate_id, "mode": j.selector_mode, "probabilities": j.probabilities,
                              "usage": j.usage, "fallback": j.fallback, "latency_seconds": time.monotonic() - started}
            except EpisodeError as failure:
                state["J_error"] = failure.error.model_dump(mode="json")
    write_json(output / "action_states.json", action_states)
    write_json(output / "planner_states.json", pick_planner_states(traces, c4.goal))
    summary["linkage"] = {str(p): link_rewards(records((path.parent / p).resolve())) for p in settings.linkage}
    totals = ledger.totals()
    summary["jev"] = {"ledger": totals, "ledger_path": str(ledger.path), "ledger_this_run": {
        "requests": totals["requests"] - spent_before["requests"],
        "confirmed_usd": totals["confirmed_usd"] - spent_before["confirmed_usd"],
        "charged_usd": totals["charged_usd"] - spent_before["charged_usd"]}}
    summary["actor"]["final"] = actor_hash(model)
    save()
    emit("initial_diagnostic_summary", summary)
    complete = all(summary["groups"].get(g, {}).get("status") == "run" for g in groups)
    return 0 if complete and summary["actor"]["initial"] == summary["actor"]["final"] else 1
