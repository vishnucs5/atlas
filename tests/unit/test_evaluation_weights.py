"""Unit tests for configurable evaluation weight resolution and validation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from atlas_adaptive.evaluator import (
    EvaluationError,
    EvaluationWeights,
    TaskEvaluationEngine,
    TaskEvaluationMetric,
)


def _clear_eval_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "ATLAS_EVAL_WEIGHTS",
        "ATLAS_EVAL_WEIGHT_FUNCTIONAL",
        "ATLAS_EVAL_WEIGHT_EFFICIENCY",
        "ATLAS_EVAL_WEIGHT_RELIABILITY",
        "ATLAS_EVAL_WEIGHT_COMPLIANCE",
        "ATLAS_EVAL_WEIGHT_USER_FEEDBACK",
        "ATLAS_CONFIG_PATH",
    ):
        monkeypatch.delenv(var, raising=False)


def test_default_weights_and_scoring(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Default weights match baseline rubric and sum to 1.0."""
    _clear_eval_env(monkeypatch)
    monkeypatch.setenv("ATLAS_HOME", str(tmp_path))

    weights = TaskEvaluationEngine.resolve_weights()
    assert weights == EvaluationWeights(
        functional=0.40,
        efficiency=0.20,
        reliability=0.20,
        compliance=0.20,
        user_feedback_blend=0.20,
    )

    result = TaskEvaluationEngine.evaluate_task(
        task_id="task_eval_default",
        tenant_id="tenant_test",
        reported_completed=True,
        verification_evidence_refs=["ev_01"],
        metrics=TaskEvaluationMetric(execution_duration_sec=10.0, token_cost_usd=0.01),
    )
    assert result.applied_weights == weights
    assert 0.0 < result.overall_score <= 1.0


def test_weight_precedence_explicit_over_env_over_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Precedence is strictly explicit > environment > config file > defaults."""
    _clear_eval_env(monkeypatch)
    config_file = tmp_path / "config.json"
    config_file.write_text(
        json.dumps(
            {
                "evaluation_weights": {
                    "functional": 0.50,
                    "efficiency": 0.10,
                    "reliability": 0.20,
                    "compliance": 0.20,
                    "user_feedback_blend": 0.15,
                }
            }
        ),
        encoding="utf-8",
    )

    # Config file applies when no env/explicit override is set.
    from_cfg = TaskEvaluationEngine.resolve_weights(config_path=config_file)
    assert from_cfg.functional == 0.50
    assert from_cfg.efficiency == 0.10
    assert from_cfg.user_feedback_blend == 0.15

    # Env overrides config file.
    monkeypatch.setenv("ATLAS_EVAL_WEIGHT_FUNCTIONAL", "0.60")
    monkeypatch.setenv("ATLAS_EVAL_WEIGHT_COMPLIANCE", "0.10")
    from_env = TaskEvaluationEngine.resolve_weights(config_path=config_file)
    assert from_env.functional == 0.60
    assert from_env.compliance == 0.10
    assert from_env.efficiency == 0.10

    # Explicit overrides both env and config file.
    from_explicit = TaskEvaluationEngine.resolve_weights(
        weights={
            "functional": 0.25,
            "efficiency": 0.25,
            "reliability": 0.25,
            "compliance": 0.25,
            "user_feedback_blend": 0.30,
        },
        config_path=config_file,
    )
    assert from_explicit.functional == 0.25
    assert from_explicit.user_feedback_blend == 0.30


def test_invalid_weight_configurations_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Invalid sums, unknown keys, booleans, and non-finite env values raise EvaluationError."""
    _clear_eval_env(monkeypatch)
    monkeypatch.setenv("ATLAS_HOME", str(tmp_path))

    with pytest.raises(EvaluationError, match="sum to 1.0"):
        TaskEvaluationEngine.resolve_weights(
            weights={"functional": 0.50, "efficiency": 0.50, "reliability": 0.50, "compliance": 0.0}
        )

    with pytest.raises(EvaluationError, match="Unknown evaluation weight"):
        TaskEvaluationEngine.resolve_weights(weights={"bogus": 0.1})

    with pytest.raises(EvaluationError, match="expected a number"):
        TaskEvaluationEngine.resolve_weights(weights={"functional": True})  # type: ignore[dict-item]

    monkeypatch.setenv("ATLAS_EVAL_WEIGHT_FUNCTIONAL", "nan")
    with pytest.raises(EvaluationError, match="must be finite"):
        TaskEvaluationEngine.resolve_weights()


def test_user_feedback_blend_uses_resolved_weight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Custom user_feedback_blend weight adjusts overall score blending deterministically."""
    _clear_eval_env(monkeypatch)
    monkeypatch.setenv("ATLAS_HOME", str(tmp_path))

    result = TaskEvaluationEngine.evaluate_task(
        task_id="task_eval_blend",
        tenant_id="tenant_test",
        reported_completed=True,
        verification_evidence_refs=["ev_01"],
        metrics=TaskEvaluationMetric(execution_duration_sec=10.0, token_cost_usd=0.01),
        user_feedback_score=0.0,
        weights={
            "functional": 0.40,
            "efficiency": 0.20,
            "reliability": 0.20,
            "compliance": 0.20,
            "user_feedback_blend": 0.50,
        },
    )
    assert result.overall_score == pytest.approx(0.50, abs=1e-4)
