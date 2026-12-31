"""ATLAS Phase 18 Decentralized Multi-Organization Task Contracts (M18.1).

Provides cryptographically negotiated SLA contracts binding independent
organizational tenants, dual-signature lifecycle enforcement, schema
validation, SLA timeout penalty evaluation, and egress field-level redaction.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class FederationContractError(Exception):
    """Base exception for Phase 18 federated contract operations."""


class ContractStateError(FederationContractError):
    """Raised when a contract lifecycle transition is invalid."""


class ContractSignatureError(FederationContractError):
    """Raised when a contract cryptographic signature is missing or invalid."""


class ContractExpiredError(FederationContractError):
    """Raised when operating on an expired federated contract."""


class ContractValidationError(FederationContractError):
    """Raised when a payload violates the contract input or output schema."""


class FederationContractStatus(StrEnum):
    """Lifecycle states for a cross-organization federated task contract."""

    DRAFT = "DRAFT"
    PROPOSED = "PROPOSED"
    SIGNED = "SIGNED"
    ACTIVE = "ACTIVE"
    TERMINATED = "TERMINATED"


_ALLOWED_TRANSITIONS: dict[FederationContractStatus, frozenset[FederationContractStatus]] = {
    FederationContractStatus.DRAFT: frozenset(
        {FederationContractStatus.PROPOSED, FederationContractStatus.TERMINATED}
    ),
    FederationContractStatus.PROPOSED: frozenset(
        {FederationContractStatus.SIGNED, FederationContractStatus.TERMINATED}
    ),
    FederationContractStatus.SIGNED: frozenset(
        {FederationContractStatus.ACTIVE, FederationContractStatus.TERMINATED}
    ),
    FederationContractStatus.ACTIVE: frozenset({FederationContractStatus.TERMINATED}),
    FederationContractStatus.TERMINATED: frozenset(),
}

_SCHEMA_TYPES: dict[str, type | tuple[type, ...]] = {
    "str": str,
    "string": str,
    "int": int,
    "integer": int,
    "float": (int, float),
    "number": (int, float),
    "bool": bool,
    "boolean": bool,
    "dict": dict,
    "object": dict,
    "list": list,
    "array": list,
}


class FederatedTaskContract(BaseModel):
    """Cryptographically negotiated SLA binding two independent organizational tenants."""

    contract_id: str = Field(default_factory=lambda: f"cnt_{uuid.uuid4().hex[:12]}")
    initiating_tenant: str
    executing_tenant: str
    task_type: str
    input_schema: dict[str, str] = Field(default_factory=dict)
    output_schema: dict[str, str] = Field(default_factory=dict)
    max_duration_seconds: float = Field(default=300.0, gt=0.0)
    sla_timeout_penalty_usd: float = Field(default=0.0, ge=0.0)
    status: FederationContractStatus = FederationContractStatus.DRAFT
    initiator_signature: str = ""
    executor_signature: str = ""
    valid_from: float = Field(default_factory=time.time)
    valid_until: float
    termination_reason: str = ""
    schema_version: str = "1.0"

    def canonical_payload(self) -> bytes:
        """Return deterministic canonical JSON bytes covered by both tenant signatures."""
        doc = {
            "contract_id": self.contract_id,
            "initiating_tenant": self.initiating_tenant,
            "executing_tenant": self.executing_tenant,
            "task_type": self.task_type,
            "input_schema": dict(sorted(self.input_schema.items())),
            "output_schema": dict(sorted(self.output_schema.items())),
            "max_duration_seconds": self.max_duration_seconds,
            "sla_timeout_penalty_usd": self.sla_timeout_penalty_usd,
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
            "schema_version": self.schema_version,
        }
        return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")

    def is_expired(self, now: float | None = None) -> bool:
        """Return True when the current timestamp is outside the validity window."""
        ts = time.time() if now is None else now
        return ts < self.valid_from or ts > self.valid_until


class DifferentialPrivacyFilter:
    """Field-level egress filter ensuring only contract-declared fields leave a tenant."""

    @staticmethod
    def redact_for_contract(
        payload: dict[str, Any],
        allowed_schema: dict[str, str],
    ) -> tuple[dict[str, Any], list[str]]:
        """Strip every field not declared in the contract schema.

        Returns a tuple of ``(sanitized_payload, stripped_field_names)``.
        """
        sanitized: dict[str, Any] = {}
        stripped: list[str] = []
        for key, value in payload.items():
            if key in allowed_schema:
                sanitized[key] = value
            else:
                stripped.append(key)
        return sanitized, sorted(stripped)


def _sign_bytes(payload: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return f"hmac_sha256:{digest}"


def _verify_bytes(payload: bytes, secret: str, signature: str) -> bool:
    if not signature or not secret:
        return False
    expected = _sign_bytes(payload, secret)
    return hmac.compare_digest(expected, signature)


def _validate_against_schema(
    payload: dict[str, Any], schema: dict[str, str], *, label: str
) -> None:
    missing = [key for key in schema if key not in payload]
    if missing:
        raise ContractValidationError(
            f"{label} missing required contract field(s): {', '.join(sorted(missing))}."
        )
    extra = [key for key in payload if key not in schema]
    if extra:
        raise ContractValidationError(
            f"{label} contains undeclared field(s): {', '.join(sorted(extra))}."
        )
    for key, type_name in schema.items():
        expected = _SCHEMA_TYPES.get(type_name.lower())
        if expected is None:
            raise ContractValidationError(f"Unsupported schema type '{type_name}' for '{key}'.")
        value = payload[key]
        # bool is a subclass of int in Python; prevent accidental acceptance.
        if expected is int and isinstance(value, bool):
            raise ContractValidationError(f"{label} field '{key}' expected int, got bool.")
        if expected == (int, float) and isinstance(value, bool):
            raise ContractValidationError(f"{label} field '{key}' expected float, got bool.")
        if not isinstance(value, expected):
            raise ContractValidationError(
                f"{label} field '{key}' expected {type_name}, got {type(value).__name__}."
            )


class ContractNegotiator:
    """Orchestrates proposing, signing, validating, activating, and enforcing SLA contracts."""

    def __init__(self) -> None:
        self._contracts: dict[str, FederatedTaskContract] = {}

    def _transition(
        self, contract: FederatedTaskContract, target: FederationContractStatus
    ) -> None:
        allowed = _ALLOWED_TRANSITIONS[contract.status]
        if target not in allowed:
            raise ContractStateError(
                f"Invalid contract transition from {contract.status} to {target}."
            )
        contract.status = target

    def propose(
        self,
        *,
        initiating_tenant: str,
        executing_tenant: str,
        task_type: str,
        input_schema: dict[str, str],
        output_schema: dict[str, str],
        initiator_secret: str,
        max_duration_seconds: float = 300.0,
        sla_timeout_penalty_usd: float = 0.0,
        validity_seconds: float = 3600.0,
        now: float | None = None,
    ) -> FederatedTaskContract:
        """Create and cryptographically sign a contract proposal from the initiating tenant."""
        if not initiating_tenant or not executing_tenant:
            raise ContractValidationError("Both initiating and executing tenants are required.")
        if initiating_tenant == executing_tenant:
            raise ContractValidationError("Federated contract requires two distinct tenants.")
        if not initiator_secret:
            raise ContractSignatureError("Initiator signing secret is required.")

        ts = time.time() if now is None else now
        contract = FederatedTaskContract(
            initiating_tenant=initiating_tenant,
            executing_tenant=executing_tenant,
            task_type=task_type,
            input_schema=dict(input_schema),
            output_schema=dict(output_schema),
            max_duration_seconds=max_duration_seconds,
            sla_timeout_penalty_usd=sla_timeout_penalty_usd,
            valid_from=ts,
            valid_until=ts + validity_seconds,
        )
        contract.initiator_signature = _sign_bytes(contract.canonical_payload(), initiator_secret)
        self._transition(contract, FederationContractStatus.PROPOSED)
        self._contracts[contract.contract_id] = contract
        return contract

    def countersign(
        self,
        contract: FederatedTaskContract,
        *,
        initiator_secret: str,
        executor_secret: str,
        now: float | None = None,
    ) -> FederatedTaskContract:
        """Verify initiator signature, counter-sign as executor, and mark SIGNED."""
        if contract.status != FederationContractStatus.PROPOSED:
            raise ContractStateError(
                f"Contract '{contract.contract_id}' must be PROPOSED before counter-signing."
            )
        if contract.is_expired(now):
            raise ContractExpiredError(f"Contract '{contract.contract_id}' is expired.")
        if not _verify_bytes(
            contract.canonical_payload(), initiator_secret, contract.initiator_signature
        ):
            raise ContractSignatureError("Invalid initiator signature on federated contract.")
        if not executor_secret:
            raise ContractSignatureError("Executor signing secret is required.")

        contract.executor_signature = _sign_bytes(contract.canonical_payload(), executor_secret)
        self._transition(contract, FederationContractStatus.SIGNED)
        self._contracts[contract.contract_id] = contract
        return contract

    def activate(
        self,
        contract: FederatedTaskContract,
        *,
        initiator_secret: str,
        executor_secret: str,
        now: float | None = None,
    ) -> FederatedTaskContract:
        """Verify both tenant signatures and validity window before activating."""
        if contract.status != FederationContractStatus.SIGNED:
            raise ContractStateError(
                f"Contract '{contract.contract_id}' must be SIGNED before activation."
            )
        if contract.is_expired(now):
            raise ContractExpiredError(f"Contract '{contract.contract_id}' is expired.")
        self.verify_signatures(
            contract, initiator_secret=initiator_secret, executor_secret=executor_secret
        )
        self._transition(contract, FederationContractStatus.ACTIVE)
        self._contracts[contract.contract_id] = contract
        return contract

    def verify_signatures(
        self,
        contract: FederatedTaskContract,
        *,
        initiator_secret: str,
        executor_secret: str,
    ) -> bool:
        """Independently verify both initiator and executor HMAC-SHA256 signatures."""
        payload = contract.canonical_payload()
        if not _verify_bytes(payload, initiator_secret, contract.initiator_signature):
            raise ContractSignatureError("Initiator signature verification failed.")
        if not _verify_bytes(payload, executor_secret, contract.executor_signature):
            raise ContractSignatureError("Executor signature verification failed.")
        return True

    def terminate(
        self, contract: FederatedTaskContract, reason: str = "Administrative termination"
    ) -> FederatedTaskContract:
        """Terminate a contract permanently."""
        contract.termination_reason = reason
        self._transition(contract, FederationContractStatus.TERMINATED)
        self._contracts[contract.contract_id] = contract
        return contract

    def validate_inputs(
        self,
        contract: FederatedTaskContract,
        inputs: dict[str, Any],
        *,
        redact_extra: bool = False,
        now: float | None = None,
    ) -> tuple[dict[str, Any], list[str]]:
        """Validate task inputs against an ACTIVE, unexpired contract."""
        if contract.status != FederationContractStatus.ACTIVE:
            raise ContractStateError(f"Contract '{contract.contract_id}' is not ACTIVE.")
        if contract.is_expired(now):
            raise ContractExpiredError(f"Contract '{contract.contract_id}' is expired.")

        stripped: list[str] = []
        effective_inputs = inputs
        if redact_extra:
            effective_inputs, stripped = DifferentialPrivacyFilter.redact_for_contract(
                inputs, contract.input_schema
            )
        _validate_against_schema(effective_inputs, contract.input_schema, label="Input")
        return effective_inputs, stripped

    def validate_outputs(
        self,
        contract: FederatedTaskContract,
        outputs: dict[str, Any],
        *,
        elapsed_seconds: float,
    ) -> dict[str, Any]:
        """Validate outputs and compute any SLA timeout penalty."""
        _validate_against_schema(outputs, contract.output_schema, label="Output")
        sla_breached = elapsed_seconds > contract.max_duration_seconds
        return {
            "contract_id": contract.contract_id,
            "valid": True,
            "sla_breached": sla_breached,
            "penalty_usd": contract.sla_timeout_penalty_usd if sla_breached else 0.0,
            "elapsed_seconds": elapsed_seconds,
            "max_duration_seconds": contract.max_duration_seconds,
        }

    def get(self, contract_id: str) -> FederatedTaskContract | None:
        return self._contracts.get(contract_id)

    def list_contracts(self, tenant_id: str | None = None) -> list[FederatedTaskContract]:
        contracts = list(self._contracts.values())
        if tenant_id is None:
            return contracts
        return [
            c
            for c in contracts
            if c.initiating_tenant == tenant_id or c.executing_tenant == tenant_id
        ]
