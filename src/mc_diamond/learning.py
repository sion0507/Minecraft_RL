"""Saved macro transitions, SMDP GAE and PPO over NanoJev's existing trainable heads."""

import math
import time
from collections.abc import Sequence
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any, Literal, cast

import torch
from torch import Tensor

from .nanojev import NanoJevAdapter, parameter_hash
from .episode import emit, forced_wait_candidate
from .model_input import choice_input
from .rewards import RewardLedger
from .rule_selector import BLOCK
from .schema import CandidateSet, EpisodeConfig, Goal, Observation, PPOConfig, SelectionResult, StepResult
from .selectors import result


@dataclass(frozen=True)
class State:
    observation: Observation
    goal: Goal
    candidates: CandidateSet
    features: Tensor
    mask: Tensor
    context: Tensor

    def __post_init__(self) -> None:
        object.__setattr__(self, "observation", Observation.model_validate(self.observation.model_dump()))
        object.__setattr__(self, "goal", Goal.model_validate(self.goal.model_dump()))
        object.__setattr__(self, "candidates", CandidateSet.model_validate(self.candidates.model_dump()))
        for key in ("features", "mask", "context"):
            object.__setattr__(self, key, getattr(self, key).detach().clone())
        expected = self.candidates.mask or [True]  # actual forced wait: value only, never an offered choice
        if (self.features.ndim != 2 or self.features.shape[0] != len(expected)
                or self.mask.dtype != torch.bool or self.mask.tolist() != expected or not self.mask.any()
                or self.context.shape != (4,) or not torch.isfinite(self.features).all()
                or not torch.isfinite(self.context).all()
                or any(c.source_obs_id != self.observation.obs_id for c in self.candidates.candidates)):
            raise ValueError("Invalid saved policy state")


@dataclass(frozen=True)
class Transition:
    state: State
    candidate_id: str | None
    old_logprob: float | None
    old_value: float
    reward: float
    discount: float
    next_value: float
    bootstrap: bool
    trace: bool
    actor_valid: bool
    valid: bool
    next_obs_id: str
    trace_break: bool = False
    next_state: State | None = None
    cancelled: bool = False

    def __post_init__(self) -> None:
        if (not all(math.isfinite(v) for v in [self.old_value, self.reward, self.discount, self.next_value])
                or not 0 <= self.discount <= 1
                or self.old_logprob is not None and (not math.isfinite(self.old_logprob) or self.old_logprob > 0)):
            raise ValueError("Nonfinite or invalid saved transition")
        offered = {c.candidate_id: allowed for c, allowed in zip(self.state.candidates.candidates, self.state.candidates.mask)}
        if self.candidate_id is not None and not offered.get(self.candidate_id):
            raise ValueError("Saved selected ID is not an allowed candidate")
        if self.actor_valid and (not self.valid or self.candidate_id is None or self.old_logprob is None
                                 or sum(self.state.candidates.mask) < 2):
            raise ValueError("Actor requires a valid local policy logprob and multiple saved choices")


def trace_masks(rows: list[Transition]) -> list[bool]:
    masks = []
    for row, following in zip(rows, rows[1:]):
        a, b = row.state.observation, following.state.observation
        masks.append(row.valid and row.bootstrap and row.trace and not row.trace_break and following.valid
            and not following.trace_break and (a.episode_id, a.attempt_id, a.objective_kind, row.next_obs_id)
            == (b.episode_id, b.attempt_id, b.objective_kind, b.obs_id)
            and (a.objective_kind == "full" or row.state.goal == following.state.goal))
    return masks + [False] if rows else []


def advantages(rows: list[Transition], gae_lambda: float = .95) -> tuple[list[float], list[float]]:
    if not 0 <= gae_lambda <= 1:
        raise ValueError("GAE lambda must be in [0, 1]")
    result = [0.] * len(rows)
    masks = trace_masks(rows)
    for index in range(len(rows) - 1, -1, -1):
        row = rows[index]
        if row.valid:
            delta = row.reward + row.discount * row.bootstrap * row.next_value - row.old_value
            result[index] = delta + row.discount * gae_lambda * (result[index + 1] if masks[index] else 0.)
    return result, [adv + row.old_value if row.valid else 0. for row, adv in zip(rows, result)]


def returns_to_end(steps: Sequence[tuple[float, float, bool, bool]]) -> list[float | None]:
    """(reward, discount, ends, linked to the next decision) -> discounted return to the end of the trace.

    None while the trace is still open, cut or invalid: such a decision has no finished return."""
    targets: list[float | None] = [None] * len(steps)
    for i in range(len(steps) - 1, -1, -1):
        reward, discount, ends, linked = steps[i]
        if ends:
            targets[i] = reward
        elif linked and i + 1 < len(steps):
            following = targets[i + 1]
            if following is not None:
                targets[i] = reward + discount * following
    return targets


def mc_returns(rows: list[Transition]) -> list[float | None]:
    return returns_to_end([(row.reward, row.discount, row.valid and not row.bootstrap, linked)
                           for row, linked in zip(rows, trace_masks(rows))])


STAGES = ("Mine ", "Approach exposed", "Walk toward exposed", "Walk toward remembered")
Cell = tuple[str, float, int]


def baseline_cell(state: State) -> Cell:
    """#56: (goal, share of the target already held, stage: what the candidates offer), as tools/exp/critic_inputs.py.

    #18: the diamond task reads its ore from the map as collect goals do. The #54 candidates (pillar, steps, dig toward
    a visible target, recovery) name no stage of their own: a visible target is stage 2 with or without a walking path.
    A goal without an item target (descend) has the one cell (goal, 0, 4)."""
    goal, observation = state.goal, state.observation
    block = BLOCK.get(goal.target, goal.target)
    targets = [c for c in observation.observed_map if c.block == block] if goal.kind in {"collect", "mine_diamond"} else []
    texts = [c.description for c in state.candidates.candidates]
    stage = next((i for i, start in enumerate(STAGES) if any(t.startswith(start) for t in texts)),
                 2 if any(c.visible for c in targets) else 3 if targets else 4)
    return goal.goal_id, round(min(1., observation.inventory.get(goal.target, 0) / goal.quantity), 2), stage


class ReturnTable:
    """#56: moving-average return per cell; a cell with few samples reads its goal's average, an unseen goal 0."""
    minimum = 5  # as the offline table

    def __init__(self, rate: float) -> None:
        if not 0 <= rate <= 1:
            raise ValueError("The table rate is the weight of the newest return: 0 to 1")
        self.rate = rate
        self.means: dict[Cell | str, tuple[float, int]] = {}

    def add(self, cell: Cell, value: float) -> None:
        for key in (cell, cell[0]):
            mean, count = self.means.get(key, (0., 0))
            # A plain mean until 1/rate samples, then the newest returns weigh more: the policy that earned them changes.
            self.means[key] = (mean + (value - mean) * max(1 / (count + 1), self.rate), count + 1)

    def value(self, cell: Cell) -> float:
        mean, count = self.means.get(cell, (0., 0))
        return mean if count >= self.minimum else self.means.get(cell[0], (0., 0))[0]


@dataclass
class Past:
    """What a learned local decision leaves for the table: no features, so 15,000 of them stay small."""
    cell: Cell
    value: float  # the table's value when the decision was learned
    reward: float
    discount: float
    ends: bool
    linked: bool = False  # to the next decision; known once that decision arrives
    scored: bool = False


class PPO:
    def __init__(self, model: NanoJevAdapter, config: PPOConfig) -> None:
        self.model, self.config = model, config
        self.optimizer = torch.optim.Adam([
            {"params": model.choice.parameters(), "lr": config.choice_lr},
            {"params": model.critics.parameters(), "lr": config.value_lr}])

    def evaluate(self, row: Transition) -> tuple[Tensor, Tensor, Tensor, bool]:
        state = row.state
        selected = next((j for j, c in enumerate(state.candidates.candidates) if c.candidate_id == row.candidate_id),
                        int(state.mask.nonzero()[0]))
        return self.model.evaluate_actions(state.features, state.mask, state.context, state.observation.objective_kind, selected)

    def update(self, rows: list[Transition], *, mc_targets: list[float] | None = None) -> dict[str, Any]:
        adv, targets = advantages(rows, self.config.gae_lambda)
        if mc_targets is not None:
            if not self.config.critic_only or len(mc_targets) != len(rows) or not all(map(math.isfinite, mc_targets)):
                raise ValueError("Explicit MC targets require critic-only learning and finite aligned targets")
            targets = mc_targets
        indices = [i for i, row in enumerate(rows) if row.valid]
        actors = [i for i in indices if rows[i].actor_valid and not self.config.critic_only]
        initial_choice = parameter_hash(self.model.choice)
        initial_critic = parameter_hash(self.model.critics)
        normalized = dict(zip(actors, [adv[i] for i in actors]))
        if actors:
            values = torch.tensor([adv[i] for i in actors], dtype=torch.float64)
            normalized = dict(zip(actors, ((values - values.mean()) / (values.std(unbiased=False) + 1e-8)).tolist()))
        with torch.no_grad():
            ratios = [float((self.evaluate(rows[i])[0] - cast(float, rows[i].old_logprob)).exp()) for i in actors]
        if not all(math.isfinite(ratio) for ratio in ratios):
            raise ValueError("Nonfinite PPO ratio")
        losses, norms, policy_losses, choice_norms = [], [], [], []
        self.model.train()
        for _ in range(self.config.epochs):
            # A permutation only changes minibatch order; candidate order inside a saved decision never changes.
            order = [indices[i] for i in torch.randperm(len(indices)).tolist()]
            for offset in range(0, len(order), self.config.minibatch):
                batch = order[offset:offset + self.config.minibatch]
                critic_losses, actor_losses, entropies = [], [], []
                if mc_targets is not None:
                    # MC warmup replays frozen features: batch the critic without evaluating the unchanged Choice head.
                    for objective in ("local", "full"):
                        group = [i for i in batch if rows[i].state.observation.objective_kind == objective]
                        if group:
                            states = [rows[i].state for i in group]
                            pooled = torch.stack([torch.cat([s.features[s.mask].mean(0), s.context.to(s.features.dtype)])
                                                  for s in states])
                            with torch.autocast(pooled.device.type, dtype=torch.bfloat16, enabled=self.model.bf16):
                                predictions = self.model.critics[objective](pooled).squeeze(-1).float()
                            expected = torch.tensor([targets[i] for i in group], device=pooled.device)
                            critic_losses.extend((predictions - expected).square().unbind())
                for i in ([] if mc_targets is not None else batch):
                    row = rows[i]
                    logprob, entropy, value, _ = self.evaluate(row)
                    critic_losses.append((value - targets[i]).square())
                    if i in normalized:
                        assert row.old_logprob is not None
                        ratio = (logprob - row.old_logprob).exp()
                        unclipped = ratio * normalized[i]
                        clipped = ratio.clamp(1 - self.config.clip, 1 + self.config.clip) * normalized[i]
                        actor_losses.append(-torch.minimum(unclipped, clipped))
                        entropies.append(entropy)
                loss = self.config.value_coefficient * torch.stack(critic_losses).mean()
                if actor_losses:
                    policy_loss = torch.stack(actor_losses).mean()
                    policy_losses.append(float(policy_loss.detach()))
                    loss = loss + policy_loss - self.config.entropy * torch.stack(entropies).mean()
                if not torch.isfinite(loss):
                    raise ValueError("Nonfinite PPO loss")
                self.optimizer.zero_grad(set_to_none=True)
                cast(Any, loss).backward()
                # The heads share no parameters: clipped apart, a large value loss cannot shrink the Choice step.
                choice_norms.append(float(torch.nn.utils.clip_grad_norm_(
                    self.model.choice.parameters(), self.config.grad_norm, error_if_nonfinite=True)))
                norm = torch.nn.utils.clip_grad_norm_(self.model.critics.parameters(),
                                                     self.config.grad_norm, error_if_nonfinite=True)
                self.optimizer.step()
                losses.append(float(loss.detach()))
                norms.append(float(norm))
        return {"valid_transitions": len(indices), "actor_transitions": len(actors), "actor_skipped": not actors,
                "initial_ratios": ratios, "advantages": adv, "returns": targets, "trace_masks": trace_masks(rows),
                "policy_losses": policy_losses,
                "losses": losses, "gradient_norms": norms, "choice_gradient_norms": choice_norms,
                "choice_changed": initial_choice != parameter_hash(self.model.choice),
                "critic_changed": initial_critic != parameter_hash(self.model.critics),
                "config": self.config.model_dump()}


class EpisodeLearner:
    def __init__(self, model: NanoJevAdapter, config: PPOConfig, seed: int, *, flush_on_finish: bool = True,
                 critic_warmup: int = 0, discovery_reward: float = 0., pilot_signal: bool = False,
                 table_rate: float | None = None, warmup_decisions: int | None = None) -> None:
        # The first `critic_warmup` rollouts train the value head only: the new critic's first targets are far off.
        self.model, self.actor_config, self.critic_warmup = model, config, critic_warmup
        self.actor_transitions = self.valid_transitions = self.excluded_transitions = self.updates = 0
        self.ppo = PPO(model, config)
        self.set_warmup_remaining(warmup_decisions)
        self.generator = torch.Generator(device=next(model.parameters()).device).manual_seed(seed)
        self.rows: list[Transition] = []
        self.pending: Transition | None = None
        self.current: State | None = None
        self.ledger: RewardLedger | None = None
        self.reward_kind: Literal["local", "full"] = "local"
        self.flush_on_finish = flush_on_finish
        self.discovery_reward = discovery_reward
        self.pilot_signal = pilot_signal
        self.tick_cost: float | None = None  # price per active tick, set by the runner (None: PLAN 8.1)
        self.update_reports: list[dict[str, Any]] = []
        # #18 (user decision 2026-11-15): local advantages subtract the return table instead of the local critic.
        # The local head still fits those returns but nothing reads it. Full rollouts need a learner without a table.
        self.table_rate = table_rate
        self.past: list[Past] = []
        self.last: Transition | None = None

    @property
    def needs_bootstrap(self) -> bool:
        return self.pending is not None

    def set_warmup_remaining(self, remaining: int | None) -> None:
        self.warmup_remaining = remaining
        warmup = self.updates < self.critic_warmup if remaining is None else bool(remaining)
        self.config = self.ppo.config = self.actor_config.model_copy(update={"critic_only": True}) if warmup else self.actor_config

    def rollout_ready(self) -> bool:
        if self.warmup_remaining is None:
            return len(self.rows) >= self.config.rollout
        size = min(self.config.rollout, self.warmup_remaining or self.config.rollout)
        return sum(not row.cancelled for row in self.rows) >= size

    def reset(self, observation: Observation) -> None:
        if self.pending is not None:
            raise ValueError("Finish the previous episode before resetting the reward ledger")
        self.ledger = RewardLedger(observation, discovery_reward=self.discovery_reward, pilot_signal=self.pilot_signal,
                                   tick_cost=self.tick_cost)
        self.reward_kind = observation.objective_kind
        self.current = None

    def begin(self, observation: Observation, goal: Goal, saved: CandidateSet) -> None:
        value_candidates = saved if saved.candidates else CandidateSet(
            candidates=[forced_wait_candidate(observation)], mask=[True], generated=1)
        encoded = choice_input(observation, goal, value_candidates)
        features = self.model.encode_candidates(encoded)
        state = State(observation, goal, saved, features, torch.tensor(encoded.mask, device=features.device),
                      torch.tensor(encoded.context, device=features.device))
        if self.pending is not None:
            with torch.no_grad():
                _, values = self.model.score_features(state.features, state.mask, state.context)
            self.append(replace(self.pending, next_value=float(values[self.reward_kind]), next_state=state))
            self.pending = None
        # Update before sampling the next action, so its logprob belongs to the new policy.
        if self.rollout_ready():
            self.update()
        self.current = state

    def select(self, observation: Observation, goal: Goal, saved: CandidateSet, _failures: Sequence[str]) -> SelectionResult:
        state = self.current
        if state is None or (observation, goal, saved) != (state.observation, state.goal, state.candidates):
            raise ValueError("Selection must use the saved decision state")
        with torch.no_grad():
            logits, values = self.model.score_features(state.features, state.mask, state.context)
            probabilities = logits.softmax(-1)
            index = int(torch.multinomial(probabilities, 1, generator=self.generator))
        return result(saved.candidates[index], "sampling", provider="local", model="C-Tianyu/NanoJev",
            probabilities=dict(zip([c.candidate_id for c in saved.candidates], probabilities.cpu().tolist())),
            logprob=float(logits.log_softmax(-1)[index]), values={k: float(v) for k, v in values.items()},
            actor_eligible=int(state.mask.sum()) > 1)

    def record(self, selection: SelectionResult, step: StepResult, *, goal_completed: bool) -> dict[str, Any]:
        state, ledger = self.current, self.ledger
        if state is None or ledger is None:
            raise ValueError("Learning record requires reset and a saved decision")
        reward = ledger.compute(state.observation, state.goal, step, goal_completed=goal_completed)
        with torch.no_grad():
            _, values = self.model.score_features(state.features, state.mask, state.context)
        valid = not step.invalid and (step.stable_boundary or reward.terminal) and step.clock_mode in {"mock", "paused"}
        offered = any(c.candidate_id == selection.candidate_id for c in state.candidates.candidates)
        own = (selection.selector_mode == "sampling" and selection.provider == "local" and not selection.fallback
               and selection.error is None)
        actor = (valid and own and selection.actor_eligible and sum(state.candidates.mask) > 1
                 and not step.cancelled and not self.config.critic_only)
        exclusion = ("invalid" if not valid else "cancelled" if step.cancelled else "critic_only" if self.config.critic_only
            else "no_candidates" if not offered else "single_candidate" if sum(state.candidates.mask) < 2
            else "fallback" if not own else None)
        row = Transition(state, selection.candidate_id if offered else None, selection.logprob if own else None,
            float(values[self.reward_kind]), reward.discounted, reward.discount, 0., not reward.terminal, not step.cancelled,
            actor, valid, step.observation.obs_id, trace_break=step.cancelled or selection.fallback, cancelled=step.cancelled)
        if row.bootstrap and valid:
            self.pending = row
        else:
            self.append(row)
        return {"value": reward.total, "kind": self.reward_kind, "discounted": reward.discounted,
            "discount": reward.discount, "components": reward.components, "task_terminal": reward.terminal,
            "transition_valid": valid,
            "actor_valid": actor, "actor_exclusion_reason": exclusion, "trace_mask": int(row.trace and not row.trace_break),
            "goal_id": state.goal.goal_id, "goal_source": state.goal.source,
            "sparse_reward_timing": "returned_boundary_last_tick"}

    def append(self, row: Transition) -> None:
        self.rows.append(row)
        self.valid_transitions += row.valid
        self.actor_transitions += row.actor_valid
        self.excluded_transitions += not row.valid
        emit("transition", {"observation": row.state.observation.model_dump(mode="json"),
            "goal": row.state.goal.model_dump(mode="json"), "candidates": row.state.candidates.model_dump(mode="json"),
            **{f.name: getattr(row, f.name) for f in fields(row) if f.name not in {"state", "next_state"}},
            "next_state": None if row.next_state is None else {
                "observation": row.next_state.observation.model_dump(mode="json"),
                "goal": row.next_state.goal.model_dump(mode="json"),
                "candidates": row.next_state.candidates.model_dump(mode="json")}})

    def rebase(self) -> list[list[Any]]:
        """Local rows read the table built from returns that ended before this rollout; returns that end now are listed."""
        if any(row.state.observation.objective_kind != "local" for row in self.rows):
            raise ValueError("The return table is the local baseline only")
        assert self.table_rate is not None
        table = ReturnTable(self.table_rate)
        for past, known in zip(self.past, returns_to_end([(p.reward, p.discount, p.ends, p.linked) for p in self.past])):
            if known is not None:
                table.add(past.cell, known)
        cells = [baseline_cell(row.state) for row in self.rows]
        self.rows[:] = [replace(row, old_value=table.value(cell),
                                next_value=table.value(baseline_cell(row.next_state)) if row.next_state else 0.)
                        for row, cell in zip(self.rows, cells)]
        masks = trace_masks(([self.last] if self.last else []) + self.rows)
        if self.last:
            self.past[-1].linked = masks.pop(0)
        self.past.extend(Past(cell, row.old_value, row.reward, row.discount, row.valid and not row.bootstrap, linked)
                         for row, cell, linked in zip(self.rows, cells, masks))
        self.last = replace(self.rows[-1], next_state=None)
        fresh = [(p, known) for p, known in zip(self.past, returns_to_end(
            [(p.reward, p.discount, p.ends, p.linked) for p in self.past])) if known is not None and not p.scored]
        for past, _ in fresh:
            past.scored = True
        return [[past.cell[0], past.value, known] for past, known in fresh]

    def update(self) -> None:
        if self.rows:
            started = time.monotonic()
            if self.table_rate is None:
                report = self.ppo.update(self.rows)
            else:
                value_rows = self.rebase()
                # The return to the task's end minus the table: lambda 1, as the #56 runs.
                self.ppo.config = self.config.model_copy(update={"gae_lambda": 1.})
                report = {**self.ppo.update(self.rows), "baseline": "table", "value_rows": value_rows}
                self.ppo.config = self.config
            remaining = self.warmup_remaining
            if remaining is not None:
                decisions = sum(not row.cancelled for row in self.rows)
                report["collected_decisions"] = decisions
                remaining = max(0, remaining - decisions)
            report["seconds"] = time.monotonic() - started  # #20 budget: update time apart from collection
            self.update_reports.append(report)
            self.updates += bool(report["valid_transitions"])
            self.set_warmup_remaining(remaining)
            emit("ppo_update", {"update": self.updates, **report})
            self.rows.clear()

    def finish(self) -> None:
        if self.pending is not None:
            # No reliable next goal/candidates: retain diagnostics, exclude the incomplete transition.
            self.append(replace(self.pending, valid=False, actor_valid=False, bootstrap=False, trace=False))
            self.pending = None
        if self.flush_on_finish or self.rollout_ready():
            self.update()


def smoke_ppo(config: EpisodeConfig, config_path: Path) -> int:
    """One short diagnostic episode; never the locked main training or a saved pilot actor."""
    import sys
    import time
    from uuid import uuid4
    from .episode import run_episode
    from .model_input import INPUT_HASH
    from .nanojev import REVISION, WEIGHTS_SHA256
    from .planner import load_planner
    from .rpc import EpisodeError, RpcSession
    from .schema import ModelConfig

    started = time.monotonic()
    learner: EpisodeLearner | None = None
    try:
        settings = config.model or ModelConfig()
        if settings.mode != "sampling" or config.planner is not None and config.planner.backend == "deepseek":
            raise ValueError("PPO requires local sampling and never uses a paid external planner")
        torch.manual_seed(settings.seed)
        model = NanoJevAdapter.load((config_path.parent / settings.checkpoint).resolve())
        initial = {"backbone": parameter_hash(model.backbone), "choice": parameter_hash(model.choice),
                   "critics": parameter_hash(model.critics)}
        emit("learning_loaded", {"model": "C-Tianyu/NanoJev", "revision": REVISION,
            "initial_weights_sha256": WEIGHTS_SHA256, "input_hash": INPUT_HASH, "seed": settings.seed,
            "ppo": config.ppo.model_dump(), "environment_backend": config.backend})
        learner = EpisodeLearner(model, config.ppo, settings.seed, discovery_reward=config.discovery_reward,
                                 pilot_signal=config.pilot_signal)
        command = config.command
        if config.backend == "mock":
            assert config.fixture is not None
            command = [sys.executable, "-m", "mc_diamond.mock_bridge", "--fixture",
                       str((config_path.parent / config.fixture).resolve())]
        assert command is not None
        planner = load_planner(config.planner, config_path, emit) if config.planner else None
        episode_id, attempt_id = str(uuid4()), str(uuid4())
        with RpcSession(command, config.rpc_timeout_seconds) as session:
            summary = run_episode(config, session.policy(), lambda: session.reset(episode_id, attempt_id), episode_id, attempt_id,
                macros=True, select=learner.select, planner=planner, verification=session.verification_log, learning=learner)
        body_unchanged = initial["backbone"] == parameter_hash(model.backbone)
        okay = (not summary.error and not summary.invalid and learner.updates > 0 and body_unchanged
                and (config.backend == "mock" or summary.pause_verified))
        emit("learning_summary", {"learning_verified": okay, "environment_backend": config.backend,
            "model_backend": "public_nanojev", "valid_transitions": learner.valid_transitions,
            "actor_transitions": learner.actor_transitions, "excluded_transitions": learner.excluded_transitions,
            "updates": learner.updates, "backbone_unchanged": body_unchanged,
            "choice_changed": initial["choice"] != parameter_hash(model.choice),
            "critic_changed": initial["critics"] != parameter_hash(model.critics),
            "reward_total": summary.reward_total, "reward_kind": learner.reward_kind,
            "wall_seconds": time.monotonic() - started, "saved_actor": False,
            "error": None if okay else "Episode/clock validation or learning update failed"})
        return 0 if okay else 1
    except (ImportError, OSError, ValueError, RuntimeError, EpisodeError) as failure:
        emit("learning_summary", {"learning_verified": False, "environment_backend": config.backend,
            "valid_transitions": learner.valid_transitions if learner else 0,
            "actor_transitions": learner.actor_transitions if learner else 0,
            "updates": learner.updates if learner else 0, "saved_actor": False,
            "wall_seconds": time.monotonic() - started, "error": str(failure)})
        print(f"smoke-ppo failed: {failure}", file=sys.stderr)
        return 1 if learner else 2
