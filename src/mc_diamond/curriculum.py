"""T17 (#18, PLAN §8.2-8.3): local blocks by failure rate, the local-end connection diagnostic, then full training.

Local advantages subtract the return table (user decision 2026-11-15, #56); full keeps the neural critic and its
critic-only warmup. The locked main run is #21: until the experiment lock (#20) exists, only mock tasks run here.
"""

import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, Self, get_args

import yaml
from pydantic import Field, model_validator

from .episode import emit
from .evaluation import SERVER_ERRORS
from .exp import run_one, write_json
from .rpc import EpisodeError
from .schema import Contract, Count, EpisodeConfig, ModelConfig, Positive, PPOConfig

LocalTask = Literal["G1", "G2", "G3", "G4"]
TASKS: tuple[LocalTask, ...] = get_args(LocalTask)
# PLAN §8.2: the goal of each task. Its start state and active-tick limit are the bridge's `--task` snapshot and default.
FIXED = {"G1": ("collect", "oak_log", 4), "G2": ("collect", "iron_ore", 3), "G3": ("descend", "safe_mining_zone", 1),
         "G4": ("mine_diamond", "diamond", 1), "C4": ("mine_diamond", "diamond", 1)}
WINDOW = 20  # latest training episodes of a task behind its failure rate
DIAGNOSTIC_SEED = 16000  # diagnostic run i samples with 16000+i; the final evaluation seeds belong to the lock


class CurriculumConfig(Contract):
    tasks: dict[LocalTask, str]  # EpisodeConfig paths, relative to this file
    full: str  # the C4 EpisodeConfig
    local_decisions: Positive = 15000
    first_block: Positive = 1000  # each task once, G1 to G4, before any failure rate exists
    block: Positive = 1000
    g4_minimum: Count = 6000
    full_decisions: Positive = 15000
    full_warmup_rollouts: Count = 2  # full critic only: 256 decisions at rollout 128
    table_rate: float = Field(default=.02, ge=0, le=1)  # local baseline: weight of the newest return in a table cell
    # User decisions 2026-11-15 (#57): 1 per 1,200 active ticks, local and full alike. None: PLAN 8.1's old rates.
    tick_cost: float | None = Field(default=1 / 1200, ge=0)
    diagnostic_runs: Positive = 5  # G1-G3 each at the end of local, then one C4 connection run
    ppo: PPOConfig = Field(default_factory=PPOConfig)
    model: ModelConfig = Field(default_factory=ModelConfig)

    @model_validator(mode="after")
    def budgets_fit(self) -> Self:
        if set(self.tasks) != set(TASKS):
            raise ValueError("The curriculum needs the four local tasks G1-G4")
        if len(TASKS) * self.first_block > self.local_decisions:
            raise ValueError("The local budget cannot hold the first blocks of the four tasks")
        if self.g4_minimum > self.local_decisions - (len(TASKS) - 1) * self.first_block:
            raise ValueError("The G4 minimum does not fit beside the other tasks' first blocks")
        if self.full_warmup_rollouts * self.ppo.rollout >= self.full_decisions:
            raise ValueError("The full critic warmup leaves no actor decisions")
        if self.ppo.critic_only or self.model.mode != "sampling":
            raise ValueError("Main training samples from the actor and trains it")
        return self


def next_task(counts: Mapping[str, int], recent: Mapping[str, Sequence[bool]], remaining: int,
              config: CurriculumConfig) -> tuple[LocalTask, str]:
    """The task of the next local block and the rule that chose it (PLAN §8.2).

    `recent[task]` holds the success of that task's finished training episodes, oldest first."""
    for task in TASKS:
        if counts[task] < config.first_block:
            return task, "first"
    # The G4 minimum comes first: once another task's block would leave less than G4 still needs, the rest is G4.
    if remaining - config.block < max(0, config.g4_minimum - counts["G4"]):
        return "G4", "g4_minimum"
    for task in TASKS:
        if not recent.get(task):
            return task, "unsampled"

    def failure_rate(task: LocalTask) -> float:
        window = recent[task][-WINDOW:]
        return window.count(False) / len(window)

    return max(TASKS, key=failure_rate), "failure_rate"  # max keeps the first of equals: G1 -> G4


def check_tasks(episodes: Mapping[str, EpisodeConfig]) -> None:
    actual = [name for name, episode in episodes.items() if episode.backend != "mock"]
    for name in actual:
        episode = episodes[name]
        if ((episode.goal.kind, episode.goal.target, episode.goal.quantity) != FIXED[name]
                or episode.command != ["node", "bridge/minecraft.js", "--task", name]
                or (episode.planner is None) != (name != "C4")):
            raise ValueError(f"{name} is not the fixed task of PLAN 8.2: goal {FIXED[name]}, the bridge's own --task {name} "
                             "start and tick limit, a planner for C4 only")
    if actual:
        raise ValueError("Actual main training needs the experiment lock (#20) and runs in #21; this command runs mock tasks only")


def train(path: Path, output: Path) -> int:
    started = time.monotonic()
    try:
        config = CurriculumConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
        files = {**{str(name): path.parent / file for name, file in config.tasks.items()}, "C4": path.parent / config.full}
        episodes = {name: EpisodeConfig.model_validate(yaml.safe_load(file.read_text(encoding="utf-8")))
                    for name, file in files.items()}
        check_tasks(episodes)
        import torch
        from .learning import EpisodeLearner
        from .nanojev import NanoJevAdapter, NanoJevSelector, parameter_hash
        from .planner import load_planner
    except (ImportError, OSError, ValueError, yaml.YAMLError) as failure:
        message = "Install mc-diamond[model] for train" if isinstance(failure, ImportError) else str(failure)
        emit("training_summary", {"phase": "refused", "error": message})
        return 2
    output.mkdir(parents=True, exist_ok=False)
    summary: dict[str, Any] = {
        "phase": "local", "error": None, "mock": True, "main_training_lock": None, "config": config.model_dump(mode="json"),
        "tasks": {name: episode.model_dump(mode="json") for name, episode in episodes.items()},
        "local": None, "diagnostic": None, "full": None, "backbone_unchanged": None, "episodes": []}

    def save() -> None:
        summary["wall_seconds"] = time.monotonic() - started
        write_json(output / "summary.json", summary)

    planner: Any = None

    def run(name: str, phase: str, identity: str, number: int, select: Any, learner: Any = None,
            limit: int | None = None, **extra: Any) -> dict[str, Any]:
        episode = episodes[name]
        if limit is not None:
            episode = episode.model_copy(update={"max_decisions": min(episode.max_decisions, limit)})
        row = {"phase": phase, "task": name, **extra,
               **run_one(episode, files[name], output, identity, number, select, learner, planner if name == "C4" else None)}
        summary["episodes"].append(row)
        save()
        emit("training_episode", {key: row[key] for key in ("phase", "task", "attempt_id", "selections", "success", "reason")})
        return row

    def collect(name: str, phase: str, learner: Any, limit: int, counter: list[int]) -> dict[str, Any]:
        counter[0] += 1
        row = run(name, phase, f"{phase}-{name}-{counter[0]}", 1, learner.select, learner, limit)
        counter[1] = 0 if row["valid"] and row["selections"] else counter[1] + 1
        if counter[1] >= 3:
            raise ValueError("Three training episodes in a row failed")
        return row

    try:
        torch.manual_seed(config.model.seed)
        model = NanoJevAdapter.load((path.parent / config.model.checkpoint).resolve())
        model.save_heads(output / "initial.safetensors")
        backbone = parameter_hash(model.backbone)
        counter = [0, 0]  # training episodes started, failed in a row

        # Local: the return table is the baseline, so the actor learns from the first rollout of every task.
        learner = EpisodeLearner(model, config.ppo, config.model.seed, flush_on_finish=False, table_rate=config.table_rate)
        learner.tick_cost = config.tick_cost
        counts: dict[str, int] = dict.fromkeys(TASKS, 0)
        recent: dict[str, list[bool]] = {task: [] for task in TASKS}
        per_task = {task: {"decisions": 0, "episodes": 0, "successes": 0, "actor_transitions": 0, "forced_decisions": 0}
                    for task in TASKS}
        blocks: list[dict[str, Any]] = []
        local: dict[str, Any] = {"decisions": 0, "blocks": blocks, "tasks": per_task, "updates": learner.update_reports}
        summary["local"] = local
        while local["decisions"] < config.local_decisions:
            remaining = config.local_decisions - local["decisions"]
            task, rule = next_task(counts, recent, remaining, config)
            size = config.first_block - counts[task] if rule == "first" else min(config.block, remaining)
            done = 0
            while done < size:
                row = collect(task, "local", learner, size - done, counter)
                taken, stats = row["selections"], per_task[task]
                done += taken
                counts[task] += taken
                local["decisions"] += taken
                stats["decisions"] += taken
                stats["episodes"] += 1
                stats["successes"] += row["success"]
                stats["actor_transitions"] += row["actor_transitions"]
                stats["forced_decisions"] += taken - row["actor_transitions"]
                # An episode cut by the end of its block neither failed nor succeeded at the task.
                if row["valid"] and row["reason"] != "decision_limit":
                    recent[task].append(row["success"])
            blocks.append({"task": task, "rule": rule, "decisions": done})
        learner.update()  # the short last rollout: 15,000 is not a multiple of 128
        local["actor_transitions"] = learner.actor_transitions
        model.save_heads(output / "local.safetensors")

        # Local end: G1-G3 and one full connection run with the learned actor. Low success is recorded, never a hold.
        summary["phase"] = "diagnostic"
        if episodes["C4"].planner is not None:
            planner = load_planner(episodes["C4"].planner, files["C4"], emit)
        runs: list[dict[str, Any]] = []
        failed_slots = 0
        slots = [(task, i) for task in TASKS[:3] for i in range(1, config.diagnostic_runs + 1)] + [("C4", 1)]
        for index, (name, i) in enumerate(slots):
            for number in (1, 2):  # server errors only: one retry on the same seed
                seed = DIAGNOSTIC_SEED + index
                row = run(name, "diagnostic", f"diagnostic-{name}-{i}", number, NanoJevSelector(model, "sampling", seed), seed=seed)
                runs.append(row)
                if row["error_code"] not in SERVER_ERRORS:
                    break
            failed_slots += not row["valid"]
        problems = [name for name, found in (
            ("no_actor_update", not any(u["actor_transitions"] and u["choice_changed"] for u in learner.update_reports)),
            ("diagnostic_error", failed_slots > 0),
            ("backbone_changed", parameter_hash(model.backbone) != backbone)) if found]
        summary["diagnostic"] = {
            "runs": runs, "successes": {name: sum(r["success"] for r in runs if r["task"] == name) for name in (*TASKS[:3], "C4")},
            "decision": "hold" if problems else "proceed", "problems": problems}
        if problems:
            summary["phase"] = "held"
            summary["backbone_unchanged"] = "backbone_changed" not in problems
            save()
            emit("training_summary", {"phase": "held", "error": None, "problems": problems, "summary": str(output / "summary.json")})
            return 1

        # Full: the first rollouts train the full critic only, then the actor learns on the rest.
        summary["phase"] = "full"

        def heads() -> dict[str, str]:
            return {"choice": parameter_hash(model.choice), "local": parameter_hash(model.critics["local"])}

        before = heads()
        optimizer = learner.ppo.optimizer.state_dict()
        learner = EpisodeLearner(model, config.ppo, config.model.seed + 1, flush_on_finish=False,
                                 critic_warmup=config.full_warmup_rollouts)
        learner.ppo.optimizer.load_state_dict(optimizer)  # one optimizer through both phases: the actor is shared
        learner.tick_cost = config.tick_cost
        warmup = config.full_warmup_rollouts * config.ppo.rollout
        full: dict[str, Any] = {"decisions": 0, "warmup_decisions": warmup, "actor_decisions": config.full_decisions - warmup,
                                "episodes": 0, "successes": 0, "updates": learner.update_reports}
        summary["full"] = full
        while full["decisions"] < config.full_decisions:
            row = collect("C4", "full", learner, config.full_decisions - full["decisions"], counter)
            full["decisions"] += row["selections"]
            full["episodes"] += 1
            full["successes"] += row["success"]
        learner.update()
        first = learner.update_reports[:config.full_warmup_rollouts]
        kept = heads()["local"] == before["local"]
        full["warmup"] = {
            "choice_unchanged": len(first) == config.full_warmup_rollouts and not any(
                r["choice_changed"] or r["actor_transitions"] for r in first),
            "full_critic_changed": len(first) == config.full_warmup_rollouts and all(r["critic_changed"] for r in first),
            "local_critic_unchanged": kept}
        full["local_critic_unchanged"] = kept
        full["actor_transitions"] = learner.actor_transitions
        summary["backbone_unchanged"] = parameter_hash(model.backbone) == backbone
        if not all(full["warmup"].values()) or not summary["backbone_unchanged"]:
            raise ValueError("The full critic warmup or the frozen body did not hold")
        model.save_heads(output / "final.safetensors")
        summary["phase"] = "completed"
    except (OSError, ValueError, RuntimeError, KeyError, EpisodeError) as failure:
        summary["error"] = f"{type(failure).__name__}: {failure} (during {summary['phase']})"
        summary["phase"] = "failed"
    save()
    emit("training_summary", {"phase": summary["phase"], "error": summary["error"], "summary": str(output / "summary.json")})
    return 1 if summary["error"] else 0
