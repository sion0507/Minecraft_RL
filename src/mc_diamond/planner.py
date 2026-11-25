"""Shared fixed prompt and provider adapters. Providers generate goals; Planning alone validates/adopts them."""

import hashlib
import json
import time
from collections.abc import Callable, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from .goals import Ask
from .jev import Post, maximum_cost
from .knowledge import KNOWLEDGE_HASH, KNOWLEDGE_SOURCE, lookup
from .model_input import INPUT_HASH, memory_counts, public_state, text
from .rpc import EpisodeError
from .schema import (DeepSeekPlannerConfig, ErrorInfo, Goal, GoalOutcome, JevConfig, LocalPlannerConfig, Observation,
                     PlannerSettings)

PROMPT = Path(__file__).with_name("planner_prompt.txt").read_text(encoding="utf-8").strip()
PROMPT_HASH = hashlib.sha256(PROMPT.encode()).hexdigest()
Emit = Callable[[str, dict[str, Any]], None]
CHAT_ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
DEEPSEEK_MODEL = "deepseek/deepseek-v4.1-flash-1017"
# OpenRouter enforces these rates on eligible routes. This snapshot has up to 1,048,576 input tokens.
DEEPSEEK_MAX_PRICE = {"prompt": "0.30", "completion": "2.50", "request": "0"}


def deepseek_request(model: str, prompt: list[dict[str, str]], max_tokens: int,
                     reasoning: bool) -> tuple[dict[str, Any], Decimal]:
    if model != DEEPSEEK_MODEL:
        raise failure("invalid_request")
    # OpenRouter documents that some providers enforce a minimum of 16 completion tokens.
    maximum = maximum_cost(DEEPSEEK_MAX_PRICE, 1_048_576, max(max_tokens, 16))
    return ({"model": model, "messages": prompt, "temperature": 0, "max_tokens": max_tokens,
             "reasoning": {"enabled": reasoning}, "usage": {"include": True},
             "provider": {"max_price": DEEPSEEK_MAX_PRICE, "require_parameters": True}},
            maximum)


def messages(observation: Observation, task: Goal, feedback: str | None,
             recent: Sequence[GoalOutcome]) -> list[dict[str, str]]:
    # Revalidate at the provider boundary: mutated model_copy objects cannot smuggle administrator fields.
    observation = Observation.model_validate(observation.model_dump())
    task = Goal.model_validate(task.model_dump())
    recent = [GoalOutcome.model_validate(goal.model_dump()) for goal in recent]
    payload = {"observation": public_state(observation), "task": task.model_dump(exclude={"goal_id"}),
               "recent_goals": [goal.model_dump(exclude={"goal_id", "start_tick", "end_tick", "planner_retries"})
                                for goal in recent],
               "knowledge": lookup(observation, task, recent, feedback),  # PLAN §5.5, applied by #17
               "feedback": feedback}
    return [{"role": "system", "content": PROMPT}, {"role": "user", "content": text(payload)}]


def sent(prompt: list[dict[str, str]]) -> dict[str, Any]:
    """Per-call log of the bounded memory and the knowledge items that went to the provider (PLAN §5.5 link)."""
    payload = json.loads(prompt[1]["content"])
    return {"memory": memory_counts(payload["observation"]), "knowledge": [entry["item"] for entry in payload["knowledge"]]}


def failure(code: Literal["planner_error", "planner_unavailable", "permission_denied", "invalid_request"] = "planner_error") -> EpisodeError:
    # Provider exceptions/HTTP bodies may contain credentials; never copy them into logs.
    return EpisodeError(ErrorInfo(code=code, message=f"Planner {code}; inspect provider access/configuration"))


class LocalPlanner:
    def __init__(self, config: LocalPlannerConfig, root: Path, emit: Emit) -> None:
        import torch
        import bitsandbytes
        import transformers
        from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

        started = time.monotonic()
        manifest = json.loads(Path(__file__).with_name("qwen_files.json").read_text())
        if manifest["model"] != config.model or manifest["revision"] != config.version:
            raise ValueError("Qwen revision mismatch")
        for name, expected in manifest["files_sha256"].items():
            with (root / name).open("rb") as handle:
                if hashlib.file_digest(handle, "sha256").hexdigest() != expected:
                    raise ValueError("Qwen file hash mismatch")
        if not torch.cuda.is_available():
            raise ValueError("Qwen smoke requires actual CUDA")
        torch.cuda.reset_peak_memory_stats()
        self.tokenizer: Any = AutoTokenizer.from_pretrained(root, local_files_only=True, trust_remote_code=False)
        quantize: Any = BitsAndBytesConfig  # Transformers' quantizer/generation annotations are incomplete.
        self.model: Any = AutoModelForCausalLM.from_pretrained(root, local_files_only=True, trust_remote_code=False,
            device_map={"": 0}, dtype=torch.bfloat16, attn_implementation="sdpa",
            quantization_config=quantize(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=torch.bfloat16))
        self.model.eval()  # type: ignore[no-untyped-call]
        self.model.requires_grad_(False)
        if not self.model.is_loaded_in_4bit or any(p.requires_grad for p in self.model.parameters()):
            raise ValueError("Planner must be frozen and actually loaded in 4-bit")
        self.config, self.emit = config, emit
        emit("planner_loaded", {"backend": "local_7b", "model": config.model, "version": config.version,
            "files_sha256": manifest["files_sha256"], "prompt_sha256": PROMPT_HASH, "input_rules_sha256": INPUT_HASH,
            "knowledge_sha256": KNOWLEDGE_HASH, "knowledge_source": KNOWLEDGE_SOURCE,
            "quantization": "nf4_double_quant_bf16", "temperature": 0, "decoding": "greedy", "do_sample": False,
            "max_new_tokens": config.max_new_tokens, "context_limit": 8192,
            "device": torch.cuda.get_device_name(), "torch": torch.__version__, "cuda": torch.version.cuda,
            "transformers": transformers.__version__, "bitsandbytes": bitsandbytes.__version__,
            "load_seconds": time.monotonic() - started, "allocated_bytes": torch.cuda.memory_allocated(),
            "peak_allocated_bytes": torch.cuda.max_memory_allocated(), "training": False})

    def __call__(self, observation: Observation, task: Goal, feedback: str | None,
                 recent: Sequence[GoalOutcome]) -> str:
        import torch

        prompt = messages(observation, task, feedback, recent)
        inputs = self.tokenizer.apply_chat_template(prompt, add_generation_prompt=True, tokenize=True,
            return_dict=True, return_tensors="pt").to(self.model.device)
        length = inputs["input_ids"].shape[-1]
        record = {"backend": "local_7b", "model": self.config.model, "version": self.config.version, "prompt_sha256": PROMPT_HASH,
                  "input_tokens": length, **sent(prompt),
                  "regeneration": feedback is not None, "cost_usd": 0.0}
        if length + self.config.max_new_tokens > 8192:
            self.emit("planner_call", {**record, "error": "context_exceeded", "latency_seconds": 0.0})
            raise failure("invalid_request")
        started = time.monotonic()
        try:
            with torch.inference_mode():
                output = self.model.generate(**inputs, do_sample=False, temperature=None, top_p=None, top_k=None,
                    max_new_tokens=self.config.max_new_tokens, pad_token_id=self.tokenizer.eos_token_id)
            reply: str = self.tokenizer.decode(output[0, length:], skip_special_tokens=True)
        except (RuntimeError, ValueError, OSError):
            self.emit("planner_call", {**record, "error": "inference_failed", "latency_seconds": time.monotonic() - started})
            raise failure() from None
        self.emit("planner_call", {**record, "input_sha256": hashlib.sha256(json.dumps(prompt).encode()).hexdigest(),
            "output_tokens": output.shape[-1] - length, "latency_seconds": time.monotonic() - started,
            "peak_allocated_bytes": torch.cuda.max_memory_allocated(), "reply": reply})
        return reply


class DeepSeekPlanner:
    """F planner over OpenRouter chat completions with the Jev key; failed requests are ledgered and never retried."""

    def __init__(self, config: DeepSeekPlannerConfig, jev_config: JevConfig, emit: Emit, post: Post | None = None,
                 *, training_run_id: str | None = None) -> None:
        from . import jev

        key = jev.api_key()
        if not key:
            raise failure("permission_denied")
        self.config, self.ledger, self.emit, self.key = config, jev.Ledger(jev_config), emit, key
        self.training_run_id = training_run_id
        self.post = post or jev.paid_http(key, config.timeout_seconds, self.ledger)
        emit("planner_loaded", {"backend": "deepseek", "provider": "openrouter", "model": config.model,
            "reasoning": config.reasoning, "temperature": 0, "max_tokens": config.max_new_tokens,
            "routing": "openrouter_price_ceiling", "max_price": DEEPSEEK_MAX_PRICE,
            "prompt_sha256": PROMPT_HASH, "input_rules_sha256": INPUT_HASH, "knowledge_sha256": KNOWLEDGE_HASH,
            "knowledge_source": KNOWLEDGE_SOURCE, "ledger": str(self.ledger.path)})

    def __call__(self, observation: Observation, task: Goal, feedback: str | None,
                 recent: Sequence[GoalOutcome]) -> str:
        from . import jev

        prompt = messages(observation, task, feedback, recent)
        request, maximum = deepseek_request(self.config.model, prompt, self.config.max_new_tokens, self.config.reasoning)
        lineage = ({"training_run_id": self.training_run_id, "attempt_id": observation.attempt_id}
                   if self.training_run_id is not None else {})
        reservation = self.ledger.reserve("f_planner", self.config.model, maximum, lineage=lineage)
        started = time.monotonic()
        status, body = self.post(CHAT_ENDPOINT, request)
        body = body if isinstance(body, dict) else {}
        usage: dict[str, Any] = body["usage"] if isinstance(body.get("usage"), dict) else {}
        row = self.ledger.reconcile(reservation, {"status": status, "model": body.get("model") or self.config.model,
               "provider": body.get("provider"), "id": body.get("id"), "input_tokens": usage.get("prompt_tokens"),
               "output_tokens": usage.get("completion_tokens"), "cost_usd": usage.get("cost"),
               "latency_seconds": round(time.monotonic() - started, 3)}, key=self.key)
        report: dict[str, Any] = {"backend": "deepseek", **row, "prompt_sha256": PROMPT_HASH,
                                  "regeneration": feedback is not None, **sent(prompt), "error": None}
        try:
            if status != 200:
                report["error"] = jev.scrub(body.get("error"), self.key)
                raise failure("planner_unavailable" if status in jev.ACCESS | jev.TRANSIENT else "planner_error")
            try:
                reply = body["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError):
                reply = None
            if body.get("model") != self.config.model or not isinstance(reply, str):
                report["error"] = "provider_error"
                raise failure()
            report["reply"] = reply.replace(self.key, "[REDACTED]")
            return str(report["reply"])
        finally:
            self.emit("planner_call", report)


def load_planner(config: PlannerSettings, config_path: Path, emit: Emit, jev: JevConfig | None = None,
                 *, training_run_id: str | None = None) -> Ask:
    if config.backend == "scripted":
        replies = iter(config.outputs)
        return lambda *_: next(replies, "")
    try:
        if config.backend == "local_7b":
            return LocalPlanner(config, (config_path.parent / config.checkpoint).resolve(), emit)
        return DeepSeekPlanner(config, jev or JevConfig(), emit, training_run_id=training_run_id)
    except (ImportError, OSError, ValueError, RuntimeError):
        raise failure() from None
