"""#20 (T19): the actual throughput benchmark, the budget it implies, and the experiment lock that gates #21.

`benchmark` runs the main training code on the actual tasks at small budgets (never a main-run start).
`budget` turns its timings into PLAN §11.2's training estimate and the evaluation plan with a 20% margin, then picks
the first fitting step of the pre-registered reduction ladder. `freeze-experiment` pins configuration, code, models,
snapshots, clock certificate, seeds, budget and open questions; `train --lock` refuses any drift from it.
"""

import gzip
import hashlib
import json
import subprocess
import time
from pathlib import Path
from statistics import fmean
from typing import Any, Literal

import yaml
from pydantic import Field

from .curriculum import TASKS, CurriculumConfig

from .evaluation import SNAPSHOTS, EvaluationConfig
from .exp import write_json
from .jev import Ledger
from .schema import Contract, DeepSeekPlannerConfig, EpisodeConfig, JevConfig

ROOT = Path(__file__).resolve().parents[2]
# Active-tick limits of the tasks (PLAN 8.2, 9.3-9.4). Real-time limits come from the evaluation run configs; the
# user removed them on 2026-12-20, so a run lasts as long as its active ticks take.
C4_TICKS, G4_TICKS = 36000, 18000
WARMUP, LOCAL = 256, 15000
ACTOR_FULL = LOCAL - WARMUP  # PLAN 8.3: 14,744 full actor decisions after the critic-only warmup
FIRST, G4_MINIMUM = 1000, 6000  # PLAN 8.2: the first block of each task and the G4 minimum
# PLAN §11.2 ladder, fixed before any result: optional runs are not scheduled, then 2 checkpoints, then 3 runs a group.
LADDER = (("core", 3), ("core", 2), ("reduced", 2))


class ExperimentConfig(Contract):
    curriculum: str  # the main curriculum the lock pins (paths relative to this file)
    benchmark: str  # same tasks at small budgets
    benchmark_output: str
    budget_output: str
    evaluation: str  # EvaluationConfig of the final runs; its scale must match the budget's plan
    information_audit: str  # stdout JSONL of the actual audit-information run
    lock: str = "experiment_lock.json"
    group: Literal["B"] = "B"
    train_seed: int = 11
    # PC-hour pool the ladder must fit (PLAN 11.1 rows still ahead were 90+10+27+13). None: no time limit (user
    # decision 2026-12-20); the ladder then moves only for the Jev cap and hours are reported, not enforced.
    pc_hours: dict[str, float] | None = None
    margin: float = Field(default=.2, ge=0)
    jev_contexts: list[str]  # ledger contexts of actual C4 Jev decisions
    f_planner_contexts: list[str]  # ledger contexts of DeepSeek V4.1 Flash planner requests
    checkpoint_seeds: list[int] = Field(min_length=3, max_length=3)
    unverified: list[str]  # questions this experiment leaves open, stated before any result


def load(path: Path) -> ExperimentConfig:
    return ExperimentConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def sha(path: Path) -> str | None:
    if not path.is_file():
        return None
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def benchmark(path: Path, output: Path) -> int:
    from .curriculum import train
    config = load(path)
    return train(path.parent / config.benchmark, output, benchmark=True)


def trace_latency(trace: Path) -> dict[str, float]:
    """Selector and planner time inside one attempt, from its trace."""
    totals = {"selections": 0., "selection_seconds": 0., "planner_calls": 0., "planner_seconds": 0.}
    with gzip.open(trace, "rt", encoding="utf-8") as handle:
        for line in handle:
            event = json.loads(line)
            if event["type"] == "selection":
                totals["selections"] += 1
                totals["selection_seconds"] += event["data"]["latency_seconds"]
            elif event["type"] == "planner_call":
                totals["planner_calls"] += 1
                totals["planner_seconds"] += event["data"].get("latency_seconds") or 0.
    return totals


def ledger_rows(contexts: list[str]) -> list[dict[str, Any]]:
    return [row for row in Ledger(JevConfig()).entries()
            if row.get("context") in contexts and row.get("status") == 200 and row.get("cost_usd") is not None]


def plan_ladder(fixed_hours: float, run_seconds: dict[str, float], available: float | None,
                cost_usd: dict[str, float], remaining_usd: float, margin: float) -> dict[str, Any]:
    """The first ladder step whose hours and Jev cost fit; the last step with its shortfall when none does."""
    options: list[dict[str, Any]] = []
    for scale, checkpoints in LADDER:
        runs = 5 if scale == "core" else 3
        final = (2 * (runs + 1) * run_seconds["A"] + runs * (run_seconds["J"] + run_seconds["F"])
                 + 6 * run_seconds["G4"] + run_seconds["S"]) / 3600
        hours = fixed_hours + (1 + margin) * (checkpoints * 3 * run_seconds["A"] / 3600 + final)
        usd = (1 + margin) * runs * (cost_usd["J"] + cost_usd["F"])
        options.append({"scale": scale, "checkpoints": checkpoints, "c4_runs_per_group": runs, "hours": hours,
                        "final_hours": (1 + margin) * final, "usd": usd,
                        "fits": (available is None or hours <= available) and usd <= remaining_usd})
    chosen = next((option for option in options if option["fits"]), options[-1])
    return {"options": options, "chosen": chosen, "feasible": chosen["fits"],
            "shortfall_hours": 0. if available is None else max(0., chosen["hours"] - available),
            "shortfall_usd": max(0., chosen["usd"] - remaining_usd)}


def budget(path: Path) -> int:
    config = load(path)
    directory = path.parent
    summary = json.loads((directory / config.benchmark_output / "summary.json").read_text(encoding="utf-8"))
    if not summary.get("benchmark") or summary["phase"] != "completed":
        raise ValueError("budget needs a completed actual benchmark")
    episodes = summary["episodes"]

    def rows(phase: str, task: str | None = None) -> list[dict[str, Any]]:
        return [e for e in episodes if e["phase"] == phase and (task is None or e["task"] == task)]

    def seconds(chosen: list[dict[str, Any]]) -> float:
        return float(sum(e["wall_seconds"] for e in chosen))

    local_updates, full_updates = summary["local"]["updates"], summary["full"]["updates"]
    if not local_updates or not full_updates or not summary["full"]["warmup_decisions"]:
        raise ValueError("The benchmark has no local update, full update or full warmup")
    # Every update but the last of a phase runs inside an attempt; the last one closes the phase outside any attempt.
    local_update = sum(u["seconds"] for u in local_updates)
    inside = local_update - local_updates[-1]["seconds"]
    local_decisions = sum(e["decisions"] for e in rows("local"))
    pace: dict[str, float] = {}  # local seconds per decision: the task's own collection plus the mean update share
    for task in TASKS:
        decisions = sum(e["decisions"] for e in rows("local", task))
        if not decisions:
            raise ValueError(f"The benchmark measured no local {task} decisions")
        pace[task] = (seconds(rows("local", task)) - inside * decisions / local_decisions) / decisions + local_update / local_decisions
    # The main run's local mix (PLAN 8.2): 1,000 each first, G4 up to 6,000, the free 6,000 priced at the slowest task.
    shares = {task: float(FIRST) for task in TASKS}
    shares["G4"] = float(G4_MINIMUM)
    shares[max(TASKS, key=lambda task: pace[task])] += LOCAL - sum(shares.values())
    h_local = sum(shares[task] * pace[task] for task in TASKS) / 3600
    local_hours = (seconds(rows("local")) + local_updates[-1]["seconds"]) / 3600
    full_wall = seconds(rows("full")) + full_updates[-1]["seconds"]
    warm_update = sum(u["seconds"] for u in full_updates if u["config"]["critic_only"])
    ppo_update = sum(u["seconds"] for u in full_updates if not u["config"]["critic_only"])
    full_decisions = summary["full"]["decisions"]
    warm_decisions = summary["full"]["warmup_decisions"]
    ppo_decisions = full_decisions - warm_decisions
    collect = (full_wall - warm_update - ppo_update) / full_decisions  # seconds per collected full decision
    h_warm = (WARMUP * collect + warm_update * WARMUP / warm_decisions) / 3600
    q_local = LOCAL / h_local
    q_full = ppo_decisions / ((ppo_decisions * collect + ppo_update) / 3600)
    # Model loading, discarded attempts and boundary writes outside committed attempts (PLAN 9.2: recovery overhead).
    overhead = max(0., summary["wall_seconds"] - seconds(episodes) - local_updates[-1]["seconds"]
                   - full_updates[-1]["seconds"]) / 3600
    h_train = h_local + ACTOR_FULL / q_full + h_warm + overhead

    diagnostic = {e["task"]: e for e in rows("diagnostic")}  # the last attempt of each slot
    if set(diagnostic) != {"G1", "G2", "G3", "C4"}:
        raise ValueError("The benchmark lacks a local-end connection run")
    c4 = diagnostic["C4"]
    latency = trace_latency(Path(c4["trace"]))
    ticks = c4["active_ticks"]
    if not ticks or not latency["selections"]:
        raise ValueError("The C4 connection run has no measured decisions")
    rest = (c4["wall_seconds"] - latency["selection_seconds"]) / ticks  # environment and planning per active tick
    per_tick = latency["selections"] / ticks
    planner_per_tick = latency["planner_calls"] / ticks
    jev = ledger_rows(config.jev_contexts)
    deepseek = ledger_rows(config.f_planner_contexts)
    if not jev or not deepseek:
        raise ValueError("No actual Jev or F planner requests in the ledger contexts")
    selector = {"A": latency["selection_seconds"] / latency["selections"], "J": fmean(r["latency_seconds"] for r in jev), "S": 0.}
    qwen = latency["planner_seconds"] / latency["planner_calls"] if latency["planner_calls"] else 0.

    evaluation_path = directory / config.evaluation
    evaluation = EvaluationConfig.model_validate(yaml.safe_load(evaluation_path.read_text(encoding="utf-8")))
    limits = {task: EpisodeConfig.model_validate(yaml.safe_load((evaluation_path.parent / name).read_text(encoding="utf-8")))
              .wall_limit_seconds for task, name in evaluation.episodes.items()}
    c4_wall = limits["C4"] if limits["C4"] is not None else float("inf")
    g4_wall = limits["G4"] if limits["G4"] is not None else float("inf")

    def episode(seconds_per_tick: float) -> tuple[float, float]:
        """Wall seconds and decisions of one final C4 run at this pace, up to whichever limit comes first."""
        wall = min(c4_wall, C4_TICKS * seconds_per_tick)
        return wall, wall / seconds_per_tick * per_tick

    walls = {group: episode(rest + per_tick * value)[0] for group, value in selector.items()}
    f_pace = rest + per_tick * selector["J"] + planner_per_tick * (fmean(r["latency_seconds"] for r in deepseek) - qwen)
    walls["F"], f_decisions = episode(f_pace)
    j_decisions = episode(rest + per_tick * selector["J"])[1]
    g4 = rows("local", "G4")
    g4_ticks = sum(e["active_ticks"] for e in g4)
    g4_decisions = sum(e["decisions"] for e in g4)
    if not g4_ticks:
        raise ValueError("The benchmark measured no G4 ticks")
    # Evaluation never updates: G4's share of the in-attempt PPO time comes off its pace.
    walls["G4"] = min(g4_wall, G4_TICKS * (seconds(g4) - inside * g4_decisions / local_decisions) / g4_ticks)
    jev_cost, deepseek_cost = fmean(r["cost_usd"] for r in jev), fmean(r["cost_usd"] for r in deepseek)
    cost = {"J": j_decisions * jev_cost,
            "F": f_decisions * jev_cost + walls["F"] / f_pace * planner_per_tick * deepseek_cost}
    spent = Ledger(JevConfig()).totals()["charged_usd"]
    main = CurriculumConfig.model_validate(yaml.safe_load((directory / config.curriculum).read_text(encoding="utf-8")))
    local_end = main.diagnostic_runs * sum(diagnostic[t]["wall_seconds"] for t in TASKS[:3])
    fixed = h_train + (local_end + walls["A"]) / 3600
    available = None if config.pc_hours is None else sum(config.pc_hours.values())
    plan = plan_ladder(fixed, walls, available, cost, JevConfig().cap_usd - spent, config.margin)
    report = {
        "benchmark": str((directory / config.benchmark_output).resolve()), "created_at": time.time(),
        "throughput": {"local_decisions_per_hour": q_local, "full_ppo_decisions_per_hour": q_full,
                       "warmup_hours": h_warm, "overhead_hours": overhead,
                       "local_actor_transitions_per_hour": sum(e["actor_transitions"] for e in rows("local")) / local_hours,
                       "full_actor_transitions_per_hour": sum(e["actor_transitions"] for e in rows("full")) / (full_wall / 3600),
                       "local_by_task": {t: {"decisions": sum(e["decisions"] for e in rows("local", t)),
                                             "hours": seconds(rows("local", t)) / 3600,
                                             "episodes": len(rows("local", t)), "seconds_per_decision": pace[t],
                                             "main_share": shares[t]} for t in TASKS},
                       "update_seconds": {"local": sum(u["seconds"] for u in local_updates), "full_warmup": warm_update,
                                          "full_ppo": ppo_update},
                       "gpu_peak_bytes": summary.get("gpu_peak_bytes")},
        "training_hours": h_train, "local_end_diagnostic_hours": (local_end + walls["A"]) / 3600,
        "c4_measurement": {"attempt_id": c4["attempt_id"], "active_ticks": ticks, "wall_seconds": c4["wall_seconds"],
                           "reason": c4["reason"], **latency, "rest_seconds_per_tick": rest},
        "episode_seconds": walls, "selector_seconds": {**selector, "F": selector["J"]},
        "api": {"jev_requests": len(jev), "jev_usd_per_request": jev_cost, "f_planner_requests": len(deepseek),
                "f_planner_usd_per_request": deepseek_cost, "per_run_usd": cost, "spent_usd": spent,
                "cap_usd": JevConfig().cap_usd},
        "pc_hours_available": available, "margin": config.margin, **plan,
        "group_run_hours": {group: (1 + config.margin) * seconds_per_run / 3600 for group, seconds_per_run in walls.items()},
        "notes": ["C4 run times extrapolate the one measured connection run to the 36,000-tick or 90-minute limit",
                  "J/F selector time and cost are the actual Jev C4 requests of the ledger; F adds the DeepSeek-minus-7B "
                  "planner latency per call", "S selection time is taken as 0; its environment and 7B planning are not",
                  "Training hours carry no margin; every evaluation carries the margin",
                  "Local hours weight each task's measured pace by the main mix; the free 6,000 go to the slowest task",
                  "Reset cost is inside each attempt's time, not reported apart"],
    }
    write_json(directory / config.budget_output, report, durable=True)
    from .episode import emit
    emit("budget", report)
    return 0 if plan["feasible"] else 1


def code_files() -> list[Path]:
    listed = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "src", "bridge",
                             "pyproject.toml", "uv.lock"],
                            cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    return sorted(ROOT / name for name in listed if (ROOT / name).is_file() and "__pycache__" not in name)


def current_state(curriculum: Path) -> dict[str, Any]:
    """What `train --lock` re-checks: code, task configs, model manifests, snapshots and the clock certificate."""
    config = CurriculumConfig.model_validate(yaml.safe_load(curriculum.read_text(encoding="utf-8")))
    tasks: dict[str, Path] = {**{name: curriculum.parent / file for name, file in config.tasks.items()},
                              "C4": curriculum.parent / config.full}
    c4 = EpisodeConfig.model_validate(yaml.safe_load(tasks["C4"].read_text(encoding="utf-8")))
    code = hashlib.sha256()
    for file in code_files():
        code.update(str(file.relative_to(ROOT)).encode() + b"\0" + (sha(file) or "").encode() + b"\n")
    nanojev = (curriculum.parent / config.model.checkpoint).resolve()
    certificate = ROOT / "worlds" / "server" / "clock-verification.json"
    return {
        "code_sha256": code.hexdigest(),
        "curriculum_sha256": sha(curriculum),
        "tasks_sha256": {name: sha(file) for name, file in sorted(tasks.items())},
        "nanojev_manifest_sha256": sha(nanojev / "SHA256_MANIFEST.json"),
        "planner": None if c4.planner is None else c4.planner.model_dump(mode="json", exclude={"checkpoint"}),
        "snapshots_sha256": {task: sha(SNAPSHOTS / task / "snapshot.json") for task in ("C4", "G1", "G2", "G3", "G4")},
        "clock_certificate": json.loads(certificate.read_text()) if certificate.is_file() else None,
    }


def verify_lock(lock: Path, curriculum: Path) -> str:
    """The lock's digest when the curriculum and everything it pins are unchanged; ValueError naming any drift."""
    pinned = json.loads(lock.read_text(encoding="utf-8"))
    if Path(pinned["curriculum"]).resolve() != curriculum.resolve():
        raise ValueError("The lock pins another curriculum")
    now = current_state(curriculum)
    drift = sorted(key for key, value in pinned["state"].items() if now.get(key) != value)
    if drift:
        raise ValueError(f"Experiment lock mismatch: {', '.join(drift)}")
    digest = sha(lock)
    if digest is None:
        raise ValueError("The experiment lock is not a file")
    return digest


def audit_passed(path: Path) -> dict[str, Any]:
    summary: dict[str, Any] | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        if event.get("type") == "information_summary":
            summary = event["data"]
    if not summary or summary.get("information_verified") is not True:
        raise ValueError("The actual information audit did not pass")
    return summary


def freeze(path: Path) -> int:
    from .knowledge import KNOWLEDGE_HASH
    from .model_input import INPUT_HASH
    from .planner import PROMPT_HASH
    config = load(path)
    directory = path.parent
    target = directory / config.lock
    if target.exists():
        raise ValueError("The experiment lock already exists; it is never overwritten")
    curriculum = (directory / config.curriculum).resolve()
    main = CurriculumConfig.model_validate(yaml.safe_load(curriculum.read_text(encoding="utf-8")))
    if (main.local_decisions, main.full_decisions, main.full_warmup_rollouts * main.ppo.rollout, main.model.seed) != (
            LOCAL, LOCAL, WARMUP, config.train_seed):
        raise ValueError("The main curriculum is not PLAN 8.2-8.3: local and full 15,000, warmup 256, the training seed")
    report = json.loads((directory / config.budget_output).read_text(encoding="utf-8"))
    if not report["feasible"]:
        raise ValueError("The budget does not fit even the reduced plan; the user decides before any lock")
    evaluation_path = directory / config.evaluation
    evaluation = EvaluationConfig.model_validate(yaml.safe_load(evaluation_path.read_text(encoding="utf-8")))
    runs = {task: evaluation_path.parent / name for task, name in evaluation.episodes.items()}
    final_c4 = EpisodeConfig.model_validate(yaml.safe_load(runs["C4"].read_text(encoding="utf-8")))
    if final_c4.jev is None or final_c4.jev.mode != evaluation.jev_mode:
        raise ValueError("The final C4 run must carry the J/F Jev settings in the evaluation's mode")
    if evaluation.scale != report["chosen"]["scale"]:
        raise ValueError(f"The evaluation scale must be the budget's {report['chosen']['scale']}")
    seeds = [config.train_seed, *config.checkpoint_seeds, *evaluation.evaluation_seeds, *evaluation.g4_seeds]
    if len(set(seeds)) != len(seeds):
        raise ValueError("Training, checkpoint and evaluation seeds must be distinct")
    audit = audit_passed(directory / config.information_audit)
    git = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    state = current_state(curriculum)
    if not (state["clock_certificate"] or {}).get("pause_verified"):
        raise ValueError("No verified clock certificate")
    lock = {
        "created_at": time.time(), "git_head": git, "group": config.group, "train_seed": config.train_seed,
        "curriculum": str(curriculum), "state": state,
        "rules_sha256": {"input": INPUT_HASH, "planner_prompt": PROMPT_HASH, "knowledge": KNOWLEDGE_HASH,
                         "s_rule_selector": sha(ROOT / "src" / "mc_diamond" / "rule_selector.py")},
        "planner_decision": "Public Qwen2.5-7B-Instruct 4-bit for A/B/J/S, unchanged; no planner training "
                            "(PLAN 5.6 condition 3 unmet, #17)",
        "initial_actor": "Public C-Tianyu/NanoJev unified-games-v1 heads, no BC, the same for A and B",
        "evaluation": {"config": str(evaluation_path.resolve()), "sha256": sha(evaluation_path),
                       **evaluation.model_dump(mode="json"), "checkpoint_candidates": report["chosen"]["checkpoints"],
                       "episodes_sha256": {task: sha(file) for task, file in runs.items()},
                       "checkpoint_seeds": config.checkpoint_seeds},
        "jev": final_c4.jev.model_dump(mode="json", exclude={"ledger"}),
        # F: the same Jev settings; DeepSeek V4.1 Flash on the shared key, ledger and cap; routing recorded per request
        "f_planner": DeepSeekPlannerConfig(backend="deepseek").model_dump(mode="json"),
        "planner_weights_manifest_sha256": sha(ROOT / "src" / "mc_diamond" / "qwen_files.json"),  # checked at every load
        "budget": {"path": str((directory / config.budget_output).resolve()), "sha256": sha(directory / config.budget_output),
                   "training_hours": report["training_hours"], "chosen": report["chosen"],
                   "pc_hours_available": report["pc_hours_available"], "api": report["api"]},
        "benchmark_summary_sha256": sha(Path(report["benchmark"]) / "summary.json"),
        "information_audit": {"path": str((directory / config.information_audit).resolve()),
                              "sha256": sha(directory / config.information_audit), "summary": audit},
        "documents_sha256": {name: sha(ROOT / name) for name in ("PLAN.md", "PRD.md", "DECISIONS.md", "AGENTS.md")},
        "unverified": config.unverified,
    }
    write_json(target, lock, durable=True)
    from .episode import emit
    emit("experiment_locked", {"lock": str(target), "sha256": sha(target), "chosen": report["chosen"]})
    return 0

