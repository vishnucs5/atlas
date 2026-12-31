"""ATLAS Task Evaluation Engine.

Evaluates task outcomes using deterministic verification evidence, enforces
multi-criteria scoring rubrics, and detects false-success claims.
"""

from __future__ import annotations

import json
import math
import os
import time
import uuid
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError, model_validator


class EvaluationError(Exception):
    """Base exception for evaluation operations."""


class EvaluationWeights(BaseModel):
    """Configurable weightage values for TaskEvaluationEngine scoring dimensions."""

    functional: float = Field(default=0.40, ge=0.0, le=1.0)
    efficiency: float = Field(default=0.20, ge=0.0, le=1.0)
    reliability: float = Field(default=0.20, ge=0.0, le=1.0)
    compliance: float = Field(default=0.20, ge=0.0, le=1.0)
    user_feedback_blend: float = Field(default=0.20, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _validate_core_sum(self) -> EvaluationWeights:
        core_total = self.functional + self.efficiency + self.reliability + self.compliance
        if abs(core_total - 1.0) > 1e-6:
            raise ValueError(
                "Core evaluation weights (functional + efficiency + reliability + compliance) "
                f"must sum to 1.0, got {core_total:.6f}."
            )
        return self


_VALID_WEIGHT_KEYS = frozenset(
    {"functional", "efficiency", "reliability", "compliance", "user_feedback_blend"}
)
_ENV_WEIGHT_MAPPING = {
    "ATLAS_EVAL_WEIGHT_FUNCTIONAL": "functional",
    "ATLAS_EVAL_WEIGHT_EFFICIENCY": "efficiency",
    "ATLAS_EVAL_WEIGHT_RELIABILITY": "reliability",
    "ATLAS_EVAL_WEIGHT_COMPLIANCE": "compliance",
    "ATLAS_EVAL_WEIGHT_USER_FEEDBACK": "user_feedback_blend",
}


class TaskDomain(StrEnum):
    """Domains of automated tasks supported by ATLAS."""

    BROWSER = "BROWSER"
    DESKTOP = "DESKTOP"
    RESEARCH = "RESEARCH"
    CODING = "CODING"
    DOCUMENT = "DOCUMENT"
    DATA = "DATA"
    ENTERPRISE = "ENTERPRISE"


class TaskEvaluationMetric(BaseModel):
    """Quantitative performance measurements of a task execution."""

    execution_duration_sec: float = 0.0
    token_cost_usd: float = 0.0
    retry_count: int = 0
    recovery_count: int = 0
    policy_denials: int = 0
    human_interventions: int = 0


class TaskEvaluationResult(BaseModel):
    """Comprehensive evaluation report for a task execution."""

    evaluation_id: str = Field(default_factory=lambda: f"eval_{uuid.uuid4().hex[:10]}")
    task_id: str
    tenant_id: str
    domain: TaskDomain = TaskDomain.ENTERPRISE
    timestamp: float = Field(default_factory=time.time)
    is_completed: bool
    is_false_success: bool = False
    overall_score: float = 0.0  # [0.0, 1.0]
    functional_score: float = 0.0
    efficiency_score: float = 0.0
    reliability_score: float = 0.0
    compliance_score: float = 0.0
    verification_evidence_refs: list[str] = Field(default_factory=list)
    failure_reasons: list[str] = Field(default_factory=list)
    metrics: TaskEvaluationMetric = Field(default_factory=TaskEvaluationMetric)
    applied_weights: EvaluationWeights = Field(default_factory=EvaluationWeights)


def _coerce_weight_mapping(raw: Any, *, source: str) -> dict[str, float]:
    """Validate and convert a raw mapping into float evaluation weight overrides."""
    if not isinstance(raw, dict):
        raise EvaluationError(f"Invalid evaluation weights in {source}: expected a JSON object.")

    unknown_keys = sorted(set(raw.keys()) - _VALID_WEIGHT_KEYS)
    if unknown_keys:
        raise EvaluationError(
            f"Unknown evaluation weight key(s) in {source}: {', '.join(unknown_keys)}."
        )

    parsed: dict[str, float] = {}
    for key, value in raw.items():
        if isinstance(value, bool):
            raise EvaluationError(f"Invalid weight '{key}' in {source}: expected a number.")
        try:
            num = float(value)
        except (TypeError, ValueError) as exc:
            raise EvaluationError(
                f"Invalid weight '{key}' in {source}: expected a numeric value."
            ) from exc
        if not math.isfinite(num):
            raise EvaluationError(f"Invalid weight '{key}' in {source}: must be finite.")
        parsed[key] = num
    return parsed


class TaskEvaluationEngine:
    """Evaluates task executions based on deterministic evidence and domain rubrics."""

    # Weights across standard dimensions
    WEIGHT_FUNCTIONAL = 0.40
    WEIGHT_EFFICIENCY = 0.20
    WEIGHT_RELIABILITY = 0.20
    WEIGHT_COMPLIANCE = 0.20
    WEIGHT_USER_FEEDBACK = 0.20

    @classmethod
    def _resolve_config_file(
        cls, config_path: Path | str | None = None
    ) -> tuple[Path | None, bool]:
        """Return (candidate_path, is_explicit) for workspace evaluation config."""
        if config_path is not None:
            return Path(config_path), True

        env_path = os.getenv("ATLAS_CONFIG_PATH")
        if env_path:
            return Path(env_path), True

        atlas_home = os.getenv("ATLAS_HOME")
        if atlas_home:
            home_path = Path(atlas_home)
            if home_path.name == ".atlas" or (home_path / "config.json").exists():
                return home_path / "config.json", False
            return home_path / ".atlas" / "config.json", False

        return Path.cwd() / ".atlas" / "config.json", False

    @classmethod
    def _load_weights_from_config(cls, config_path: Path | str | None = None) -> dict[str, float]:
        """Load `evaluation_weights` from `.atlas/config.json` when present."""
        resolved, is_explicit = cls._resolve_config_file(config_path)
        if resolved is None or not resolved.exists():
            if is_explicit:
                raise EvaluationError(f"Evaluation config file not found: {resolved}")
            return {}

        try:
            data = json.loads(resolved.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise EvaluationError(
                f"Failed to read evaluation weights from config file '{resolved}'."
            ) from exc

        if not isinstance(data, dict):
            raise EvaluationError(f"Invalid config format in '{resolved}': expected a JSON object.")

        raw_weights = data.get("evaluation_weights")
        if raw_weights is None:
            return {}
        return _coerce_weight_mapping(raw_weights, source=str(resolved))

    @classmethod
    def _load_weights_from_env(cls) -> dict[str, float]:
        """Load evaluation weight overrides from ATLAS_EVAL_WEIGHT* environment variables."""
        overrides: dict[str, float] = {}

        json_raw = os.getenv("ATLAS_EVAL_WEIGHTS", "").strip()
        if json_raw:
            try:
                parsed_json = json.loads(json_raw)
            except json.JSONDecodeError as exc:
                raise EvaluationError("Invalid JSON in ATLAS_EVAL_WEIGHTS.") from exc
            overrides.update(_coerce_weight_mapping(parsed_json, source="ATLAS_EVAL_WEIGHTS"))

        for env_var, field_name in _ENV_WEIGHT_MAPPING.items():
            raw_val = os.getenv(env_var, "").strip()
            if not raw_val:
                continue
            try:
                num = float(raw_val)
            except ValueError as exc:
                raise EvaluationError(
                    f"Invalid numeric value for environment variable {env_var}."
                ) from exc
            if not math.isfinite(num):
                raise EvaluationError(
                    f"Invalid numeric value for environment variable {env_var}: must be finite."
                )
            overrides[field_name] = num

        return overrides

    @classmethod
    def resolve_weights(
        cls,
        weights: EvaluationWeights | dict[str, float] | None = None,
        *,
        config_path: Path | str | None = None,
    ) -> EvaluationWeights:
        """Resolve evaluation weights using precedence: explicit > env > config > defaults."""
        if isinstance(weights, EvaluationWeights):
            return weights

        merged: dict[str, float] = {
            "functional": cls.WEIGHT_FUNCTIONAL,
            "efficiency": cls.WEIGHT_EFFICIENCY,
            "reliability": cls.WEIGHT_RELIABILITY,
            "compliance": cls.WEIGHT_COMPLIANCE,
            "user_feedback_blend": cls.WEIGHT_USER_FEEDBACK,
        }
        merged.update(cls._load_weights_from_config(config_path=config_path))
        merged.update(cls._load_weights_from_env())

        if weights is not None:
            merged.update(_coerce_weight_mapping(weights, source="explicit weights argument"))

        try:
            return EvaluationWeights(**merged)
        except ValidationError as exc:
            raise EvaluationError(f"Invalid evaluation weights configuration: {exc}") from exc

    @classmethod
    def evaluate_task(
        cls,
        task_id: str,
        tenant_id: str,
        reported_completed: bool,
        verification_evidence_refs: list[str],
        metrics: TaskEvaluationMetric,
        domain: TaskDomain = TaskDomain.ENTERPRISE,
        baseline_duration_sec: float = 30.0,
        baseline_cost_usd: float = 0.05,
        user_feedback_score: float | None = None,
        context: dict[str, Any] | None = None,
        weights: EvaluationWeights | dict[str, float] | None = None,
        config_path: Path | str | None = None,
    ) -> TaskEvaluationResult:
        """Evaluate task performance against objective execution evidence."""
        resolved_weights = cls.resolve_weights(weights=weights, config_path=config_path)
        failure_reasons: list[str] = []

        # 1. False Success Detection
        # If an agent claims completion without verifiable evidence, flag as false success
        is_false_success = False
        if reported_completed and not verification_evidence_refs:
            is_false_success = True
            failure_reasons.append(
                "False success detected: Task reported completed without verifiable execution evidence."
            )

        if not reported_completed:
            functional_score = 0.0
            failure_reasons.append("Task lifecycle status is not completed.")
        elif is_false_success:
            functional_score = 0.0
        else:
            functional_score = 1.0

        # 2. Compliance Score (penalize policy denials)
        if metrics.policy_denials > 0:
            compliance_score = max(0.0, 1.0 - (metrics.policy_denials * 0.5))
            failure_reasons.append(f"Recorded {metrics.policy_denials} policy denial(s).")
        else:
            compliance_score = 1.0

        # 3. Reliability Score (penalize retries, recoveries, human interventions)
        penalties = (
            (metrics.retry_count * 0.15)
            + (metrics.recovery_count * 0.30)
            + (metrics.human_interventions * 0.25)
        )
        reliability_score = max(0.0, 1.0 - penalties)

        # 4. Efficiency Score (measured against baselines)
        duration_ratio = baseline_duration_sec / max(metrics.execution_duration_sec, 0.1)
        cost_ratio = baseline_cost_usd / max(metrics.token_cost_usd, 0.0001)
        efficiency_score = min(1.0, max(0.0, (duration_ratio * 0.5) + (cost_ratio * 0.5)))

        # 5. Compute Overall Weighted Score
        if is_false_success or not reported_completed:
            overall_score = 0.0
        else:
            raw_score = (
                (functional_score * resolved_weights.functional)
                + (compliance_score * resolved_weights.compliance)
                + (reliability_score * resolved_weights.reliability)
                + (efficiency_score * resolved_weights.efficiency)
            )
            if user_feedback_score is not None:
                feedback_weight = resolved_weights.user_feedback_blend
                clamped_feedback = min(1.0, max(0.0, user_feedback_score))
                raw_score = (raw_score * (1.0 - feedback_weight)) + (
                    clamped_feedback * feedback_weight
                )
            overall_score = round(min(1.0, max(0.0, raw_score)), 4)

        return TaskEvaluationResult(
            task_id=task_id,
            tenant_id=tenant_id,
            domain=domain,
            is_completed=reported_completed and not is_false_success,
            is_false_success=is_false_success,
            overall_score=overall_score,
            functional_score=functional_score,
            efficiency_score=round(efficiency_score, 4),
            reliability_score=round(reliability_score, 4),
            compliance_score=round(compliance_score, 4),
            verification_evidence_refs=verification_evidence_refs,
            failure_reasons=failure_reasons,
            metrics=metrics,
            applied_weights=resolved_weights,
        )
