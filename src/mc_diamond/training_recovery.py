"""Episode-boundary recovery and the physical attempt records that survive it."""

import gzip
import json
import os
import random
import time
import zlib
from dataclasses import asdict, fields
from pathlib import Path
from typing import Any

import torch

from .exp import write_json
from .jev import Ledger
from .learning import EpisodeLearner, Past, State, Transition
from .schema import CandidateSet, Goal, JevConfig, Observation


def pack_state(state: State | None) -> dict[str, Any] | None:
    if state is None:
        return None
    return {"observation": state.observation.model_dump(mode="json"), "goal": state.goal.model_dump(mode="json"),
            "candidates": state.candidates.model_dump(mode="json"), "features": state.features,
            "mask": state.mask, "context": state.context}


def unpack_state(data: dict[str, Any], device: torch.device) -> State:
    return State(Observation.model_validate(data["observation"]), Goal.model_validate(data["goal"]),
                 CandidateSet.model_validate(data["candidates"]), data["features"].to(device),
                 data["mask"].to(device), data["context"].to(device))


def pack_transition(row: Transition) -> dict[str, Any]:
    return {**{field.name: getattr(row, field.name) for field in fields(row) if field.name not in {"state", "next_state"}},
            "state": pack_state(row.state), "next_state": pack_state(row.next_state)}


def unpack_transition(data: dict[str, Any], device: torch.device) -> Transition:
    return Transition(**{**data, "state": unpack_state(data["state"], device),
                        "next_state": unpack_state(data["next_state"], device) if data["next_state"] is not None else None})


def save_boundary(path: Path, provenance: dict[str, Any], state: dict[str, Any], learner: EpisodeLearner) -> None:
    if learner.pending is not None:
        raise ValueError("Recovery requires an episode boundary with no pending transition")
    temporary = path.with_suffix(".tmp")
    with temporary.open("wb") as handle:
        torch.save({"version": 1, "provenance": provenance, "state": state, "heads": learner.model.heads(),
                    "model_training": learner.model.training, "warmup_remaining": learner.warmup_remaining,
                    "optimizer": learner.ppo.optimizer.state_dict(), "policy_rng": learner.generator.get_state(),
                    "python_rng": random.getstate(), "torch_rng": torch.get_rng_state(),
                    "cuda_rng": torch.cuda.get_rng_state_all() if next(learner.model.parameters()).is_cuda else [],
                    "rows": [pack_transition(row) for row in learner.rows], "past": [asdict(past) for past in learner.past],
                    "last": pack_transition(learner.last) if learner.last is not None else None,
                    "counts": [learner.actor_transitions, learner.valid_transitions, learner.excluded_transitions, learner.updates],
                    "updates": learner.update_reports}, handle)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)
    # Persist the rename as well as the contents.
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def load_boundary(path: Path, provenance: dict[str, Any]) -> dict[str, Any]:
    # Adam can keep scalar step counters on CPU even when parameters are on CUDA.
    checkpoint = torch.load(path, map_location="cpu", weights_only=True)
    if not isinstance(checkpoint, dict) or checkpoint.get("version") != 1 or checkpoint.get("provenance") != provenance:
        raise ValueError("Recovery checkpoint version, model or task configuration mismatch")
    return dict(checkpoint)


def restore(checkpoint: dict[str, Any], learner: EpisodeLearner) -> None:
    if checkpoint["heads"].keys() != learner.model.heads().keys():
        raise ValueError("Recovery checkpoint heads mismatch")
    learner.model.load_state_dict(checkpoint["heads"], strict=False)
    learner.model.train(checkpoint["model_training"])
    learner.ppo.optimizer.load_state_dict(checkpoint["optimizer"])
    (learner.actor_transitions, learner.valid_transitions, learner.excluded_transitions, learner.updates) = checkpoint["counts"]
    learner.warmup_remaining = checkpoint["warmup_remaining"]
    learner.config = learner.actor_config.model_copy(update={"critic_only": bool(learner.warmup_remaining)})
    learner.ppo.config = learner.config
    learner.update_reports[:] = checkpoint["updates"]
    device = next(learner.model.parameters()).device
    learner.rows[:] = [unpack_transition(row, device) for row in checkpoint["rows"]]
    learner.past[:] = [Past(**past) for past in checkpoint["past"]]
    learner.last = unpack_transition(checkpoint["last"], device) if checkpoint["last"] is not None else None
    learner.current = learner.pending = learner.ledger = None
    learner.generator.set_state(checkpoint["policy_rng"])
    random.setstate(checkpoint["python_rng"])
    torch.set_rng_state(checkpoint["torch_rng"])
    if checkpoint["cuda_rng"]:
        torch.cuda.set_rng_state_all(checkpoint["cuda_rng"])


def read_record(path: Path) -> dict[str, Any]:
    return dict(json.loads(path.read_text(encoding="utf-8")))


def attempt_record(path: Path, row: dict[str, Any]) -> dict[str, Any]:
    """Recover observable work even when an attempt ended before returning a summary."""
    if row.get("valid"):
        return {**row, "unreturned_selections": 0}
    trace = Path(row["trace"])
    steps = decisions = selections = ticks = actor = 0
    try:
        with gzip.open(trace, "rt", encoding="utf-8") as handle:
            for line in handle:
                event = json.loads(line)
                kind, data = event["type"], event["data"]
                if kind == "selection":
                    selections += 1
                elif kind == "step_received":
                    steps += 1
                    decisions += not data["cancelled"]
                    ticks += data["actual_ticks"]
                elif kind == "transition":
                    actor += data["actor_valid"]
                elif kind == "error" and "error_code" not in row:
                    row.update(error_code=data["code"], error=data["message"])
    except (FileNotFoundError, EOFError, gzip.BadGzipFile, zlib.error, UnicodeDecodeError, json.JSONDecodeError):
        pass  # The last trace record may have been cut by process termination.
    last_write = max(path.stat().st_mtime, trace.stat().st_mtime if trace.exists() else 0.)
    return {**row, "decisions": max(decisions, row.get("decisions", 0)),
            "selections": max(selections, row.get("selections", 0)), "active_ticks": max(ticks, row.get("active_ticks", 0)),
            "actor_transitions": max(actor, row.get("actor_transitions", 0)),
            "wall_seconds": row.get("wall_seconds", max(0., last_write - row["started_at"])),
            "unreturned_selections": max(0, selections - steps)}


NO_API = {"api_calls": 0, "api_unconfirmed_calls": 0, "api_confirmed_usd": 0., "api_charged_usd": 0.}


def api_costs(config: JevConfig, run_id: str) -> dict[str, dict[str, float]]:
    attempts: dict[str, dict[str, float]] = {}
    for request in Ledger(config).entries():
        if request.get("training_run_id") == run_id:
            totals = attempts.setdefault(request["attempt_id"], NO_API.copy())
            cost = request["cost_usd"]
            totals["api_calls"] += 1
            totals["api_unconfirmed_calls"] += cost is None
            totals["api_confirmed_usd"] += cost or 0.
            totals["api_charged_usd"] += request["reserved_usd"] if cost is None else cost
    return attempts


def start_session(output: Path) -> tuple[float, bool]:
    session = output / "session.json"
    started = time.time()
    elapsed: float = 0.
    complete = True
    if session.exists():
        previous = read_record(session)
        if "wall_seconds" in previous:
            elapsed = previous["wall_seconds"]
            complete = previous["wall_time_complete"]
        else:
            last_write = max(path.stat().st_mtime for path in output.rglob("*") if path.is_file())
            elapsed = previous["prior_seconds"] + max(0., last_write - previous["started_at"])
            complete = False
    write_json(session, {"started_at": started, "prior_seconds": elapsed})
    return elapsed, complete
