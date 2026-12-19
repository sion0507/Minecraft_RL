"""Local curriculum, connection diagnostic and full training with episode-boundary recovery.

Local advantages subtract the return table (user decision 2026-11-15, #56); full keeps the neural critic and its
critic-only warmup. Actual tasks run only as the #20 throughput benchmark or under a verified experiment lock (#21).
"""

import fcntl
import hashlib
import os
import pickle
import random
import shutil
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Self, get_args
from uuid import uuid4

import yaml
from pydantic import Field, model_validator

from .episode import emit
from .evaluation import SERVER_ERRORS
from .goals import Ask
from .selectors import Selector
from .exp import run_one, write_json
from .rpc import EpisodeError
from .schema import Contract, Count, EpisodeConfig, JevConfig, ModelConfig, Positive, PPOConfig
from .training_recovery import finish_session, start_session

if TYPE_CHECKING:
    from .learning import EpisodeLearner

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
    full_decisions: int = Field(default=15000, ge=2)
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


def check_tasks(episodes: Mapping[str, EpisodeConfig]) -> bool:
    """Refuses actual tasks that differ from PLAN 8.2 and paid planning off the shared ledger; True when any is actual."""
    actual = [name for name, episode in episodes.items() if episode.backend != "mock"]
    for name in actual:
        episode = episodes[name]
        if ((episode.goal.kind, episode.goal.target, episode.goal.quantity) != FIXED[name]
                or episode.command != ["node", "bridge/minecraft.js", "--task", name]
                or (episode.planner is None) != (name != "C4")):
            raise ValueError(f"{name} is not the fixed task of PLAN 8.2: goal {FIXED[name]}, the bridge's own --task {name} "
                             "start and tick limit, a planner for C4 only")
    c4 = episodes["C4"]
    if c4.planner is not None and c4.planner.backend == "deepseek" and c4.jev is not None:
        shared = JevConfig()
        if c4.jev.cap_usd > shared.cap_usd or Path(c4.jev.ledger).expanduser().resolve() != Path(shared.ledger).expanduser().resolve():
            raise ValueError("Paid C4 planning must use the shared Jev ledger and a cap of at most US$10")
    return bool(actual)


class BoundaryWriteError(Exception):
    """A verified reset cannot start collecting until the checkpoint is on disk."""


def train(path: Path, output: Path, *, resume: bool = False, lock: Path | None = None, benchmark: bool = False) -> int:
    """Mock tasks run freely; actual ones only as the #20 benchmark (never a main-run start) or under a matching lock."""
    try:
        config = CurriculumConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
        files = {**{str(name): path.parent / file for name, file in config.tasks.items()}, "C4": path.parent / config.full}
        episodes = {name: EpisodeConfig.model_validate(yaml.safe_load(file.read_text(encoding="utf-8")))
                    for name, file in files.items()}
        actual = check_tasks(episodes)
        if benchmark and lock is not None:
            raise ValueError("The benchmark is not the locked main run")
        if actual and not benchmark and lock is None:
            raise ValueError("Actual main training needs the experiment lock (#20): pass --lock")
        from .experiment import verify_lock
        locked = verify_lock(lock, path) if lock is not None else None
        output = output.resolve()
        recovery = output / "recovery.pt"
        if resume:
            if not recovery.is_file():
                raise ValueError("No complete episode boundary in the requested output directory")
        else:
            output.mkdir(parents=True, exist_ok=False)
        with (output / ".training.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            started = time.monotonic()
            prior_seconds, wall_time_complete = start_session(output)
            try:
                return run_training(path, output, config, files, episodes, resume, started, prior_seconds, wall_time_complete,
                                    mode={"mock": not actual, "benchmark": benchmark, "main_training_lock": locked})
            except (Exception, KeyboardInterrupt) as failure:
                finish_session(output, prior_seconds + time.monotonic() - started, wall_time_complete)
                if isinstance(failure, KeyboardInterrupt):
                    emit("training_summary", {"phase": "interrupted", "error": "Interrupted during training startup"})
                    return 130
                raise
    except (ImportError, OSError, ValueError, RuntimeError, KeyError, EOFError, pickle.UnpicklingError, yaml.YAMLError) as failure:
        message = "Install mc-diamond[model] for train" if isinstance(failure, ImportError) else str(failure)
        emit("training_summary", {"phase": "refused", "error": message})
        return 2


def run_training(path: Path, output: Path, config: CurriculumConfig, files: dict[str, Path],
                 episodes: dict[str, EpisodeConfig], resume: bool, started: float, prior_seconds: float,
                 wall_time_complete: bool, mode: dict[str, Any]) -> int:
    import torch

    from .learning import EpisodeLearner
    from .nanojev import NanoJevAdapter, NanoJevSelector, parameter_hash
    from .planner import load_planner
    from .training_recovery import NO_API, api_costs, attempt_record, load_boundary, read_record, restore, save_boundary

    torch.manual_seed(config.model.seed)
    model = NanoJevAdapter.load((path.parent / config.model.checkpoint).resolve())
    backbone = parameter_hash(model.backbone)
    settings = config.model_dump(mode="json")
    task_settings = {name: episode.model_dump(mode="json") for name, episode in episodes.items()}
    provenance = {
        "configuration": settings, "tasks": task_settings, "backbone": backbone, "initial_heads": parameter_hash(model.choice),
        "fixtures": {name: hashlib.sha256((files[name].parent / episode.fixture).read_bytes()).hexdigest()
                     for name, episode in episodes.items() if episode.fixture is not None},
        **mode,
    }
    recovery = output / "recovery.pt"
    checkpoint = load_boundary(recovery, provenance) if resume else None
    if not resume:
        model.save_heads(output / "initial.safetensors")
    attempts = output / "attempts"
    attempts.mkdir(exist_ok=True)
    warmup = config.full_warmup_rollouts * config.ppo.rollout
    midpoint = config.full_decisions // 2
    candidate_counts = {"local": config.local_decisions, "full_mid": midpoint, "final": config.full_decisions}
    state: dict[str, Any] = checkpoint["state"] if checkpoint is not None else {
        "summary": {"phase": "local", "error": None, **mode, "run_id": uuid4().hex,
                    "config": settings, "tasks": task_settings, "diagnostic": None, "full": None,
                    "backbone_unchanged": None, "episodes": [], "checkpoint_candidates": {},
                    "local": {"decisions": 0, "blocks": [], "tasks": {
                        task: {"decisions": 0, "episodes": 0, "successes": 0, "actor_transitions": 0, "forced_decisions": 0}
                        for task in TASKS}}},
        "recent": {task: [] for task in TASKS}, "block": None, "training_episodes": 0,
        "diagnostic_index": 0, "diagnostic_retry": 0, "scripted_calls": 0,
    }
    summary: dict[str, Any] = state["summary"]

    def new_learner(full: bool) -> EpisodeLearner:
        learner = EpisodeLearner(model, config.ppo, config.model.seed + int(full), flush_on_finish=False,
                                 warmup_decisions=warmup if full else None,
                                 table_rate=None if full else config.table_rate)
        learner.tick_cost = config.tick_cost
        return learner

    full_phase = summary["full"] is not None
    learner = new_learner(full_phase)
    if checkpoint is not None:
        restore(checkpoint, learner)
    summary["full" if full_phase else "local"]["updates"] = learner.update_reports

    def commit() -> None:
        save_boundary(recovery, provenance, state, learner)
        write_json(output / "summary.json", {**summary, "wall_seconds": prior_seconds + time.monotonic() - started})

    planner: Ask | None = None
    planner_config = episodes["C4"].planner
    jev_config = episodes["C4"].jev or JevConfig()
    if planner_config is not None and planner_config.backend == "scripted":
        replies = planner_config.outputs

        def scripted_plan(*_args: Any) -> str:
            index = state["scripted_calls"]
            state["scripted_calls"] += 1
            return replies[index] if index < len(replies) else ""

        planner = scripted_plan

    def run(name: str, phase: str, identity: str, select: Selector, *, limit: int | None = None,
            midpoint_in_episode: int | None = None, **extra: Any) -> tuple[dict[str, Any], dict[str, Any] | None]:
        number = 1
        while (attempts / f"{identity}-{number}.json").exists():
            number += 1
        stem = f"{identity}-{number}"
        record = attempts / f"{stem}.json"
        # Only the mock backend writes step receipts; an actual lost reply leaves the attempt marked incomplete (#20).
        step_journal = attempts / f"{stem}.steps.jsonl" if episodes[name].backend == "mock" else None
        attempt: dict[str, Any] = {"phase": phase, "task": name, "attempt_id": f"{identity}:{number}",
                                   "trace": str(output / f"{stem}.jsonl.gz"), "started_at": time.time(), **extra}
        if step_journal is not None:
            attempt["step_journal"] = str(step_journal)
        write_json(record, attempt, durable=True)
        attempt_started = time.monotonic()
        candidate = None

        def verified_reset() -> None:
            try:
                commit()
                publish_candidate("local")
            except (OSError, ValueError, RuntimeError) as failure:
                raise BoundaryWriteError(str(failure)) from failure
            attempt["reset_verified"] = True

        def at_midpoint() -> None:
            nonlocal candidate
            learner.update()
            candidate = save_candidate("full_mid", attempt["attempt_id"])

        try:
            row = run_one(episodes[name], files[name], output, identity, number, select,
                          learner if limit is not None else None, planner if name == "C4" else None,
                          decision_limit=limit, after_reset=verified_reset, reset_after_limit=phase == "full",
                          milestone=(midpoint_in_episode, at_midpoint) if midpoint_in_episode is not None else None,
                          step_journal=step_journal)
            attempt.update(row)
        except KeyboardInterrupt:
            attempt.update(reason="interrupted")
            raise
        finally:
            attempt["wall_seconds"] = time.monotonic() - attempt_started
            write_json(record, attempt, durable=True)
        emit("training_episode", {key: attempt[key] for key in ("phase", "task", "attempt_id", "selections", "success", "reason")})
        return {"phase": phase, "task": name, "reset_verified": attempt.get("reset_verified", False), **extra, **row}, candidate

    def collect(name: str, phase: str, limit: int, midpoint_in_episode: int | None = None) -> dict[str, Any]:
        for _ in range(3):
            identity = f"{phase}-{name}-{state['training_episodes'] + 1}"
            scripted_before = state["scripted_calls"]
            row, candidate = run(name, phase, identity, learner.select, limit=limit, midpoint_in_episode=midpoint_in_episode)
            if row["valid"] and row["decisions"]:
                state["training_episodes"] += 1
                summary["episodes"].append(row)
                if candidate is not None:
                    summary["checkpoint_candidates"]["full_mid"] = candidate
                return row
            state["scripted_calls"] = scripted_before
            if row["reset_verified"]:
                restore(load_boundary(recovery, provenance), learner)
        raise ValueError("Three training episodes in a row failed")

    def candidate_path(label: str, attempt_id: str) -> Path:
        return output / f"{attempt_id.replace(':', '-')}-{label}.safetensors"

    def candidate_entry(label: str, attempt_id: str) -> dict[str, Any]:
        target = candidate_path(label, attempt_id)
        with target.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        return {"decisions": candidate_counts[label], "attempt_id": attempt_id, "path": str(target), "sha256": digest}

    def save_candidate(label: str, attempt_id: str) -> dict[str, Any]:
        target = candidate_path(label, attempt_id)
        model.save_heads(target)
        with target.open("rb") as handle:
            os.fsync(handle.fileno())
        entry = candidate_entry(label, attempt_id)
        emit("checkpoint_candidate", {"label": label, **entry})
        return entry

    def publish_candidate(label: str) -> None:
        candidate = summary["checkpoint_candidates"].get(label)
        target = output / f"{label}.safetensors"
        if candidate is not None and not target.exists():
            temporary = output / f"{label}.tmp"
            shutil.copyfile(candidate["path"], temporary)
            temporary.replace(target)

    status = 0
    failure_message = None
    try:
        if summary["phase"] == "local":
            local = summary["local"]
            while local["decisions"] < config.local_decisions:
                if state["block"] is None:
                    remaining = config.local_decisions - local["decisions"]
                    counts = {task: stats["decisions"] for task, stats in local["tasks"].items()}
                    task, rule = next_task(counts, state["recent"], remaining, config)
                    size = config.first_block - counts[task] if rule == "first" else min(config.block, remaining)
                    state["block"] = {"task": task, "rule": rule, "size": size, "decisions": 0}
                block = state["block"]
                task = block["task"]
                row = collect(task, "local", block["size"] - block["decisions"])
                taken, stats = row["decisions"], local["tasks"][task]
                local["decisions"] += taken
                block["decisions"] += taken
                stats["decisions"] += taken
                stats["episodes"] += 1
                stats["successes"] += row["success"]
                stats["actor_transitions"] += row["actor_transitions"]
                stats["forced_decisions"] += taken - row["actor_transitions"]
                if row["reason"] != "decision_limit":
                    state["recent"][task].append(row["success"])
                if block["decisions"] == block["size"]:
                    local["blocks"].append({key: block[key] for key in ("task", "rule", "decisions")})
                    state["block"] = None
            learner.update()  # Finish the short rollout at exactly the local budget.
            local["actor_transitions"] = learner.actor_transitions
            summary["checkpoint_candidates"]["local"] = save_candidate("local", summary["episodes"][-1]["attempt_id"])
            summary["phase"] = "diagnostic"
            summary["diagnostic"] = {"runs": [], "decision": "pending"}

        if summary["phase"] in {"diagnostic", "full"} and planner_config is not None and planner_config.backend != "scripted":
            # Planner construction runs again after recovery and must leave the training RNG stream alone.
            device = next(model.parameters()).device
            python_rng = random.getstate()
            try:
                with torch.random.fork_rng(devices=[device] if device.type == "cuda" else []):
                    planner = load_planner(planner_config, files["C4"], emit, jev_config, training_run_id=summary["run_id"])
            finally:
                random.setstate(python_rng)

        if summary["phase"] == "diagnostic":
            diagnostic = summary["diagnostic"]
            runs = diagnostic["runs"]
            slots = [(task, i) for task in TASKS[:3] for i in range(1, config.diagnostic_runs + 1)] + [("C4", 1)]
            while state["diagnostic_index"] < len(slots):
                index = state["diagnostic_index"]
                name, slot = slots[index]
                seed = DIAGNOSTIC_SEED + index
                row, _ = run(name, "diagnostic", f"diagnostic-{name}-{slot}", NanoJevSelector(model, "sampling", seed), seed=seed)
                runs.append(row)
                summary["episodes"].append(row)
                if row["error_code"] in SERVER_ERRORS and not state["diagnostic_retry"]:
                    state["diagnostic_retry"] = 1
                else:
                    state["diagnostic_retry"] = 0
                    state["diagnostic_index"] += 1
            last_by_slot = {row["attempt_id"].split(":")[0]: row for row in runs}
            problems = [name for name, found in (
                ("no_actor_update", not any(u["actor_transitions"] and u["choice_changed"] for u in learner.update_reports)),
                ("diagnostic_error", any(not row["valid"] for row in last_by_slot.values())),
                ("backbone_changed", parameter_hash(model.backbone) != backbone)) if found]
            diagnostic.update(successes={name: sum(r["success"] for r in runs if r["task"] == name) for name in (*TASKS[:3], "C4")},
                              decision="hold" if problems else "proceed", problems=problems)
            if problems:
                summary.update(phase="held", backbone_unchanged="backbone_changed" not in problems)
                commit()
            else:
                optimizer = learner.ppo.optimizer.state_dict()
                state["local_critic_hash"] = parameter_hash(model.critics["local"])
                learner = new_learner(full=True)
                learner.ppo.optimizer.load_state_dict(optimizer)
                summary["phase"] = "full"
                summary["full"] = {"decisions": 0, "warmup_decisions": warmup, "actor_decisions": config.full_decisions - warmup,
                                   "episodes": 0, "successes": 0, "updates": learner.update_reports}

        if summary["phase"] == "full":
            full = summary["full"]
            while full["decisions"] < config.full_decisions:
                until_midpoint = midpoint - full["decisions"]
                row = collect("C4", "full", config.full_decisions - full["decisions"],
                              until_midpoint if until_midpoint > 0 else None)
                full["decisions"] += row["decisions"]
                full["episodes"] += 1
                full["successes"] += row["success"]
            learner.update()
            first = [row for row in learner.update_reports if row["config"]["critic_only"]]
            warmup_counted = sum(row["collected_decisions"] for row in first) == warmup
            kept = parameter_hash(model.critics["local"]) == state["local_critic_hash"]
            full["warmup"] = {
                "choice_unchanged": warmup_counted and not any(
                    r["choice_changed"] or r["actor_transitions"] for r in first),
                "full_critic_changed": warmup_counted and all(r["critic_changed"] for r in first),
                "local_critic_unchanged": kept}
            full["local_critic_unchanged"] = kept
            full["actor_transitions"] = learner.actor_transitions
            summary["backbone_unchanged"] = parameter_hash(model.backbone) == backbone
            if not all(full["warmup"].values()) or not summary["backbone_unchanged"]:
                raise ValueError("The full critic warmup or the frozen body did not hold")
            summary["checkpoint_candidates"]["final"] = save_candidate("final", summary["episodes"][-1]["attempt_id"])
            summary["phase"] = "completed"
            commit()
        status = int(summary["phase"] == "held")
    except (OSError, ValueError, RuntimeError, KeyError, EpisodeError, BoundaryWriteError, KeyboardInterrupt) as failure:
        status = 130 if isinstance(failure, KeyboardInterrupt) else 1
        failure_message = f"{type(failure).__name__}: {failure} (during {summary['phase']})"
        if recovery.exists():
            summary = load_boundary(recovery, provenance)["state"]["summary"]
        summary.update(phase="interrupted" if status == 130 else "failed", error=failure_message)

    accepted = {row["attempt_id"] for row in summary["episodes"]}
    costs = api_costs(jev_config, summary["run_id"]) if planner_config is not None and planner_config.backend == "deepseek" else {}
    records = []
    history = []
    for record in sorted(attempts.glob("*.json"), key=lambda file: (file.stat().st_mtime, file.name)):
        saved = read_record(record)
        row = attempt_record(record, saved)
        attempt_id = row["attempt_id"]
        row.update(costs.get(attempt_id, NO_API))
        row["status"] = "committed" if attempt_id in accepted else "discarded"
        records.append(row)
        for label in candidate_counts:
            if candidate_path(label, attempt_id).is_file():
                selected = summary["checkpoint_candidates"].get(label)
                history.append({"label": label, **candidate_entry(label, attempt_id),
                                "status": "committed" if selected and selected["attempt_id"] == attempt_id else "discarded"})
    for label in ("local", "final"):
        publish_candidate(label)
    training = [row for row in records if row["phase"] != "diagnostic"]
    committed = sum(row["decisions"] for row in summary["episodes"] if row["phase"] != "diagnostic")
    discarded = [row for row in records if row["status"] == "discarded"]
    discarded_decisions = sum(row["decisions"] for row in discarded if row["phase"] != "diagnostic")
    audited = {row["attempt_id"] for row in records}
    if torch.cuda.is_available():  # per session; a resumed run keeps the highest (#21)
        summary["gpu_peak_bytes"] = max(summary.get("gpu_peak_bytes", 0), torch.cuda.max_memory_allocated())
    summary.update(attempts=records, checkpoint_history=history,
                   training_decisions={"committed": committed, "discarded": discarded_decisions,
                                       "physical": committed + discarded_decisions,
                                       "complete": accepted <= audited and all(row["execution_complete"] for row in training)},
                   discarded_attempts={key: sum(row[key] for row in discarded) for key in
                       ("actor_transitions", "active_ticks", "wall_seconds", *NO_API,
                        "unreturned_selections")},
                   wall_seconds=prior_seconds + time.monotonic() - started, wall_time_complete=wall_time_complete)
    finish_session(output, summary["wall_seconds"], wall_time_complete)
    write_json(output / "summary.json", summary, durable=True)
    emit("training_summary", {"phase": summary["phase"], "error": failure_message, "summary": str(output / "summary.json")})
    return status
