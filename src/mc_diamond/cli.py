import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

import yaml
from pydantic import ValidationError

from . import evaluation
from .episode import emit, error_summary, run_episode
from .doctor import doctor
from .clock import verify_clock
from .information import audit_information
from .rpc import EpisodeError, RpcSession
from .schema import CandidateSet, EpisodeConfig, ErrorInfo, Goal, LocalPlannerConfig, Observation, SelectionResult
from .rule_selector import rule_select
from .selectors import first_candidate, result


def human_select(observation: Observation, _goal: Goal, saved: CandidateSet, _failures: Sequence[str]) -> SelectionResult:
    """#36 feasibility diagnostic: the operator only picks among the generated candidates; code executes and judges."""
    ores = sorted((sum((a - b) ** 2 for a, b in zip(s.position, observation.position)), s.block, [int(v) for v in s.position])
                  for s in observation.observed_map if s.block.endswith("_ore"))
    print(f"\n남은 {observation.remaining_ticks}틱 | 위치 {[round(v, 1) for v in observation.position]} | 체력 {observation.health:g}"
          f" | 도구 {observation.tool} | 인벤토리 {observation.inventory}", file=sys.stderr)
    if ores:
        print("관측한 광석: " + ", ".join(f"{block} {position}" for _, block, position in ores[:10]), file=sys.stderr)
    for index, candidate in enumerate(saved.candidates, 1):
        print(f"  {index}. {candidate.action_kind}: {candidate.description} {json.dumps(candidate.params)[:160]}", file=sys.stderr)
    while True:
        print(f"번호 (1-{len(saved.candidates)}): ", end="", file=sys.stderr, flush=True)
        answer = sys.stdin.readline()
        if not answer:
            raise EOFError("human selector input closed")
        if answer.strip().isdigit() and 1 <= int(answer) <= len(saved.candidates):
            return result(saved.candidates[int(answer) - 1], "human")


def main() -> int:
    parser = argparse.ArgumentParser(prog="mc-diamond")
    parser.add_argument("command", choices=["doctor", "smoke-episode", "smoke-movement", "smoke-macros", "verify-clock", "prepare-world",
                                            "audit-information", "evaluate", "smoke-model", "smoke-planner", "smoke-ppo", "smoke-jev", "pilot-wood", "pilot-signal", "train",
                                            "diagnose-g4", "diagnose-initial", "benchmark", "budget", "freeze-experiment"])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path("runs/wood-pilot"))
    parser.add_argument("--resume", action="store_true", help="train: resume from the last saved episode boundary")
    parser.add_argument("--lock", type=Path, help="train: the experiment lock (#20) required for actual tasks")
    parser.add_argument("--correction-reason")
    parser.add_argument("--correction-lr", type=float)
    parser.add_argument("--initial-evaluation-reference",type=Path)
    parser.add_argument("--signal-exception-reason")
    parser.add_argument("--diagnostic-fixture", choices=["wood", "wood_tool", "wood_break", "wood_hazard", "wood_drop", "empty",
        "production", "production_no_tool", "production_no_fuel", "production_hazard", "iron", "diamond", "diamond_given",
        "ascent_pillar", "ascent_ledge", "ascent_stair", "safe_drop", "recover_table", "unsafe_cut"])
    place = parser.add_mutually_exclusive_group()
    place.add_argument("--start", type=int, nargs=3, metavar=("X", "Y", "Z"), help="prepare-world: C4-G3 surface start block")
    place.add_argument("--g4", type=int, nargs=3, metavar=("X", "Y", "Z"), help="prepare-world: user-confirmed G4 start block")
    parser.add_argument("--select", choices=["fixed", "human", "rule"], default="fixed",
                        help="human = operator picks candidates (#36 feasibility diagnostic, no wall limit); rule = selector S")
    parser.add_argument("--groups", default="A,B,J,F,S", help="evaluate: comma-separated groups of the planned slots to run")
    parser.add_argument("--task", default="C4,G4", help="evaluate: C4, G4 or both")
    parser.add_argument("--phase", choices=["pretrain"], help="diagnose-g4: pretrain = initial actor, 2 short runs (PLAN 7.2)")
    args = parser.parse_args()
    if args.command!="pilot-signal" and (args.initial_evaluation_reference is not None or args.signal_exception_reason is not None):
        parser.error("Initial signal exceptions apply only to pilot-signal")
    if args.phase is not None and args.command != "diagnose-g4":
        parser.error("--phase applies only to diagnose-g4")
    if (args.resume or args.lock) and args.command != "train":
        parser.error("--resume and --lock apply only to train")
    if args.command == "prepare-world" and args.start is None and args.g4 is None:
        parser.error("prepare-world requires --start X Y Z or --g4 X Y Z")
    try:
        if args.command == "evaluate":
            return evaluation.main(args.config, args.groups, args.task, emit)
        if args.command in {"diagnose-g4", "diagnose-initial"}:
            if "--output" not in sys.argv or (args.command == "diagnose-g4" and args.phase != "pretrain"):
                raise ValueError("diagnose-g4 needs --phase pretrain; both need --output (a new directory)")
            from . import initial_diagnostics
            if args.command == "diagnose-g4":
                return initial_diagnostics.diagnose_g4(args.config, args.output)
            return initial_diagnostics.diagnose_initial(args.config, args.output, set(args.groups.split(",")))
        if args.command == "train":
            if "--output" not in sys.argv:
                raise ValueError("train requires --output: a new directory, or the same directory with --resume")
            from .curriculum import train
            return train(args.config, args.output, resume=args.resume, lock=args.lock)
        if args.command in {"benchmark", "budget", "freeze-experiment"}:
            from . import experiment
            if args.command == "benchmark":
                if "--output" not in sys.argv:
                    raise ValueError("benchmark requires --output (a new directory)")
                return experiment.benchmark(args.config, args.output)
            return experiment.budget(args.config) if args.command == "budget" else experiment.freeze(args.config)
        with args.config.open(encoding="utf-8") as handle:
            config = EpisodeConfig.model_validate(yaml.safe_load(handle))
        if args.command == "pilot-wood":
            if args.select != "fixed" or args.diagnostic_fixture:
                raise ValueError("pilot-wood uses NanoJev sampling and the natural G1 reset")
            try:
                from .wood_pilot import pilot_wood
            except ImportError:
                emit("pilot_summary", {"error": "Install mc-diamond[model] for pilot-wood", "restored_initial": False})
                return 2
            return pilot_wood(config, args.config, args.output, args.correction_reason, args.correction_lr)
        if args.command == "pilot-signal":
            if args.select!="fixed" or args.diagnostic_fixture or args.correction_reason or args.correction_lr is not None:
                raise ValueError("pilot-signal uses one natural G1 campaign without corrections or selector overrides")
            try:
                from .signal_pilot import pilot_signal
            except ImportError:
                emit("pilot_signal_summary", {"error": "Install mc-diamond[model] for pilot-signal", "restored_initial": False})
                return 2
            return pilot_signal(config,args.config,args.output,args.initial_evaluation_reference,args.signal_exception_reason)
        if args.command == "smoke-planner" and config.planner is None:
            config = config.model_copy(update={"planner": LocalPlannerConfig(backend="local_7b")})
        episode_id, attempt_id = str(uuid4()), str(uuid4())
        if args.command == "smoke-model":
            if args.select != "fixed" or args.diagnostic_fixture:
                raise ValueError("smoke-model uses the configured NanoJev selector and natural reset")
            from .model_smoke import smoke_model
            return smoke_model(config, args.config)
        if args.command == "smoke-ppo":
            if args.select != "fixed" or args.diagnostic_fixture:
                raise ValueError("smoke-ppo uses the configured local sampling policy and natural reset")
            try:
                from .learning import smoke_ppo
            except ImportError:
                emit("learning_summary", {"learning_verified": False, "error": "Install mc-diamond[model] for smoke-ppo"})
                return 2
            return smoke_ppo(config, args.config)

        if args.command == "smoke-jev":
            if args.select != "fixed" or args.diagnostic_fixture:
                raise ValueError("smoke-jev uses the configured Jev selector and natural reset")
            from .jev import smoke_jev
            return smoke_jev(config, args.config)
        if args.select == "human":
            if args.command != "smoke-macros" or config.backend != "rpc" or args.diagnostic_fixture:
                raise ValueError("The human selector runs only natural actual smoke-macros")
            config = config.model_copy(update={"wall_limit_seconds": None})  # thinking happens while paused
        if args.diagnostic_fixture and (args.command != "smoke-macros" or config.backend != "rpc"):
            raise ValueError("Diagnostic fixtures require actual smoke-macros")
        if args.command == "doctor":
            report = doctor()
            emit("doctor", report)
            for name, probe in report.probes.items():
                if probe.status != "available":
                    print(f"{name}: {probe.status}: {probe.detail}", file=sys.stderr)
            return 0 if report.ready else 1
        if args.command in {"verify-clock", "prepare-world", "audit-information"} and config.backend != "rpc":
            emit("error", ErrorInfo(code="invalid_config", message="Actual Minecraft backend required; use configs/minecraft.yaml"))
            print("Actual Minecraft backend required; use configs/minecraft.yaml", file=sys.stderr)
            return 2
        command = config.command
        if config.backend == "mock":
            assert config.fixture is not None
            fixture = (args.config.parent / config.fixture).resolve()
            command = [sys.executable, "-m", "mc_diamond.mock_bridge", "--fixture", str(fixture)]
        assert command is not None
        planner = None
        if args.command in {"smoke-planner", "smoke-episode", "smoke-macros", "smoke-movement"} and config.planner is not None:
            from .planner import load_planner
            planner = load_planner(config.planner, args.config, emit, config.jev)
        with RpcSession(command, config.rpc_timeout_seconds) as session:
            if args.command == "prepare-world":
                emit("world_prepared", {**session._call("prepare_world", {"start": list(args.start)} if args.start else {"g4": list(args.g4)}, admin=True)})
                return 0
            if args.command == "verify-clock":
                return 0 if verify_clock(session) else 1
            if args.command == "audit-information":
                return 0 if audit_information(session) else 1
            def reset() -> Observation:
                if not args.diagnostic_fixture:
                    return session.reset(episode_id, attempt_id)
                prepared = session._call("information_fixture", {"variant": "ore", "exposed": False,
                    "scope": args.diagnostic_fixture, "episode_id": episode_id, "attempt_id": attempt_id}, admin=True)
                if prepared.get("fixture_ready") is not True:
                    raise ValueError("Diagnostic fixture was not verified")
                emit("diagnostic_fixture", {"scope": args.diagnostic_fixture, "natural_task": False, **prepared})
                return session.policy().observe()
            summary = run_episode(config, session.policy(), reset,
                                  episode_id, attempt_id, movement=args.command == "smoke-movement",
                                  macros=args.command in {"smoke-macros", "smoke-planner"},
                                  select={"human": human_select, "rule": rule_select}.get(args.select, first_candidate),
                                  planner=planner,
                                  verification=session.verification_log
                                  if args.command in {"smoke-macros", "smoke-planner"} else None)
        if summary.error or summary.invalid:
            print(f"Episode stopped: {summary.reason}", file=sys.stderr)
            return 1
        if summary.clock_mode == "unverified":
            print("Pause unverified; run verify-clock with the actual backend", file=sys.stderr)
            return 1
        if args.command == "smoke-movement" and not summary.movement_completed:
            return 1
        if args.command in {"smoke-macros", "smoke-planner"} and not summary.goal_completed:
            return 1
        return 0
    except (OSError, ValueError, yaml.YAMLError, ValidationError):
        emit("error", ErrorInfo(code="invalid_config", message="Cannot load valid configuration"))
        print("Cannot load valid configuration", file=sys.stderr)
        return 2
    except EpisodeError as failure:
        emit("error", failure.error)
        if args.command == "verify-clock":
            emit("clock_summary", {"planned_trials": 63, "pause_verified": False,
                                   "clock_mode": "unverified", "error": failure.error.model_dump(mode="json")})
            return 1
        if args.command == "prepare-world":
            return 1
        if args.command == "audit-information":
            emit("information_summary", {"information_verified": False,
                                        "error": failure.error.model_dump(mode="json")})
            return 1
        emit("summary", error_summary(config, episode_id, attempt_id, failure.error, 0.0))
        print(failure.error.message, file=sys.stderr)
        return 1
