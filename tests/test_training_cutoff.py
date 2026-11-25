import gzip
import json
from pathlib import Path
from typing import Any

import pytest

import test_curriculum


@pytest.mark.parametrize("boundary", ["midpoint", "final", "task_terminal"])
def test_train_requires_a_valid_transition_at_checkpoint_boundaries(
        boundary: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    decision = {"midpoint": 15, "final": 30, "task_terminal": 32}[boundary]
    write_task = test_curriculum.write_task

    def with_unstable_boundary(directory: Path, name: str, **kwargs: Any) -> Path:
        path = write_task(directory, name, **kwargs)
        if name == "C4":
            fixture = path.with_suffix(".json")
            data = json.loads(fixture.read_text())
            data["steps"][decision - 1]["stable_boundary"] = False
            fixture.write_text(json.dumps(data))
        return path

    monkeypatch.setattr(test_curriculum, "write_task", with_unstable_boundary)
    status, summary, _, _ = test_curriculum.train(tmp_path, monkeypatch, capsys,
        local_decisions=36, first_block=9, block=9, g4_minimum=9,
        diagnostic_runs=1, full_decisions=32 if boundary == "task_terminal" else 30, full_warmup_rollouts=1)

    if boundary == "task_terminal":
        assert status == 0 and summary["full"]["decisions"] == 32
        assert summary["checkpoint_candidates"]["final"]["decisions"] == 32
        with gzip.open(summary["episodes"][-1]["trace"], "rt") as handle:
            steps = [row["data"] for row in map(json.loads, handle) if row["type"] == "transition"]
        assert steps[-1]["valid"] and not steps[-1]["bootstrap"]
        return

    assert status == 1 and summary["phase"] == "failed"
    assert summary["full"]["decisions"] == 0
    assert "final" not in summary["checkpoint_candidates"] and "full_mid" not in summary["checkpoint_candidates"]
    assert not (tmp_path / "run" / "final.safetensors").exists()
    attempts = [row for row in summary["attempts"] if row["phase"] == "full"]
    assert [(row["status"], row["decisions"], row["error_code"]) for row in attempts] == [
        ("discarded", decision, "invalid_step")] * 3
    if boundary == "midpoint":
        assert not list((tmp_path / "run").glob("*-full_mid.safetensors"))
    else:
        assert [row["status"] for row in summary["checkpoint_history"] if row["label"] == "full_mid"] == ["discarded"] * 3
