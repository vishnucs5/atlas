"""ATLAS Phase 18 Zero-Trust Cross-Tenant Mesh Gateway (M18.2).

Enforces DID-based peer identity validation, strict 30-second TTL + nonce +
monotonic sequence replay protection, egress differential privacy redaction,
and reciprocal dual-custody Action Firewall authorization on both sides of
an organizational boundary.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
import uuid
from typing import Any

from atlas_core.contracts.action import ComputerAction
from atlas_core.contracts.policy import PolicyDecisionType
from atlas_policy.firewall import ActionFirewall
from pydantic import BaseModel, Field

from atlas_federation.contract import (
    ContractNegotiator,
    FederatedTaskContract,
    FederationContractStatus,
)

_DID_PATTERN = re.compile(r"^did:atlas:org:[A-Za-z0-9_.-]+:tenant:[A-Za-z0-9_.-]+$")


class CrossOrgSecurityError(Exception):
    """Base exception for zero-trust cross-organization gateway violations."""


class InvalidDIDError(CrossOrgSecurityError):
    """Raised when a participant DID does not match the strict ATLAS DID grammar."""


class ReplayAttackError(CrossOrgSecurityError):
    """Raised when a nonce or non-monotonic sequence number is replayed."""


class DelegationExpiredError(CrossOrgSecurityError):
    """Raised when a cross-org delegation exceeds its TTL window."""


class ReciprocalAuthError(CrossOrgSecurityError):
    """Raised when cryptographic delegation authentication or counter-signing fails."""


class FirewallDeniedError(CrossOrgSecurityError):
    """Raised when either local or partner Action Firewall denies the action."""


class PeerQuarantinedError(CrossOrgSecurityError):
    """Raised when a peer tenant has been quarantined due to repeated violations."""


class CrossOrgDelegation(BaseModel):
    """Zero-trust verifiable delegation passed across organizational boundaries."""

    delegation_id: str = Field(default_factory=lambda: f"del_{uuid.uuid4().hex[:12]}")
    contract_id: str
    source_did: str
    target_did: str
    source_tenant: str
    target_tenant: str
    task_instance_id: str
    allowed_action_types: list[str]
    sanitized_inputs: dict[str, Any] = Field(default_factory=dict)
    context_merkle_root: str
    nonce: str = Field(default_factory=lambda: secrets.token_hex(16))
    sequence_number: int = Field(ge=1)
    issued_at: float = Field(default_factory=time.time)
    expires_at: float
    cryptographic_token: str = ""
    reciprocal_signature: str = ""

    def canonical_payload(self) -> bytes:
        doc = {
            "delegation_id": self.delegation_id,
            "contract_id": self.contract_id,
            "source_did": self.source_did,
            "target_did": self.target_did,
            "source_tenant": self.source_tenant,
            "target_tenant": self.target_tenant,
            "task_instance_id": self.task_instance_id,
            "allowed_action_types": sorted(self.allowed_action_types),
            "sanitized_inputs": self.sanitized_inputs,
            "context_merkle_root": self.context_merkle_root,
            "nonce": self.nonce,
            "sequence_number": self.sequence_number,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
        }
        return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")


def build_atlas_did(organization_id: str, tenant_id: str) -> str:
    """Build and validate a canonical W3C-compatible ATLAS DID."""
    did = f"did:atlas:org:{organization_id}:tenant:{tenant_id}"
    validate_did(did)
    return did


def validate_did(did: str) -> None:
    """Validate that a string conforms to the ATLAS DID format."""
    if not _DID_PATTERN.match(did):
        raise InvalidDIDError(f"Malformed ATLAS DID: '{did}'.")


def _hmac_token(payload: bytes, secret: str) -> str:
    return f"ed25519_hmac:{hmac.new(secret.encode('utf-8'), payload, hashlib.sha256).hexdigest()}"


def _verify_token(payload: bytes, secret: str, token: str) -> bool:
    if not secret or not token:
        return False
    return hmac.compare_digest(_hmac_token(payload, secret), token)


class CrossTenantMeshGateway:
    """Perimeter gateway enforcing dual-custody firewalling and replay-safe delegations."""

    def __init__(
        self,
        *,
        organization_id: str,
        tenant_id: str,
        signing_secret: str,
        firewall: ActionFirewall | None = None,
        ttl_seconds: float = 30.0,
        max_violations_before_quarantine: int = 3,
    ) -> None:
        if not signing_secret:
            raise ReciprocalAuthError("Gateway signing secret must be non-empty.")
        self.organization_id = organization_id
        self.tenant_id = tenant_id
        self.did = build_atlas_did(organization_id, tenant_id)
        self._signing_secret = signing_secret
        self.firewall = firewall or ActionFirewall()
        self.ttl_seconds = ttl_seconds
        self.max_violations_before_quarantine = max_violations_before_quarantine

        self._outbound_seq: dict[str, int] = {}
        self._inbound_last_seq: dict[str, int] = {}
        self._seen_nonces: set[str] = set()
        self._violation_counts: dict[str, int] = {}
        self._quarantined_dids: set[str] = set()
        self._audit_log: list[dict[str, Any]] = []

    def _record_violation(self, peer_did: str, reason: str) -> None:
        count = self._violation_counts.get(peer_did, 0) + 1
        self._violation_counts[peer_did] = count
        if count >= self.max_violations_before_quarantine:
            self._quarantined_dids.add(peer_did)
        self._audit_log.append(
            {
                "event": "violation",
                "peer_did": peer_did,
                "reason": reason,
                "count": count,
                "quarantined": peer_did in self._quarantined_dids,
                "timestamp": time.time(),
            }
        )

    def is_quarantined(self, peer_did: str) -> bool:
        return peer_did in self._quarantined_dids

    def _authorize_actions(
        self,
        *,
        action_types: list[str],
        task_instance_id: str,
        parameters: dict[str, Any],
        side: str,
    ) -> None:
        for action_type in action_types:
            action = ComputerAction(
                action_id=f"act_{uuid.uuid4().hex[:12]}",
                task_id=task_instance_id,
                session_id=f"fed_sess_{self.tenant_id}",
                action_type=action_type,
                parameters=parameters,
                idempotency_key=f"fed_{side}_{task_instance_id}_{action_type}_{uuid.uuid4().hex[:8]}",
            )
            decision = self.firewall.evaluate(action)
            if decision.decision == PolicyDecisionType.DENY:
                raise FirewallDeniedError(
                    f"{side.capitalize()} Action Firewall denied '{action_type}': {decision.reason}"
                )

    def dispatch_delegation(
        self,
        *,
        contract: FederatedTaskContract,
        negotiator: ContractNegotiator,
        target_gateway_did: str,
        task_instance_id: str,
        inputs: dict[str, Any],
        allowed_action_types: list[str],
        context_merkle_root: str,
        now: float | None = None,
    ) -> tuple[CrossOrgDelegation, list[str]]:
        """Authorize, redact, and sign an outbound cross-organization delegation."""
        validate_did(target_gateway_did)
        if contract.status != FederationContractStatus.ACTIVE:
            raise CrossOrgSecurityError(f"Contract '{contract.contract_id}' is not ACTIVE.")
        if contract.initiating_tenant != self.tenant_id:
            raise ReciprocalAuthError(
                f"Gateway tenant '{self.tenant_id}' is not initiator of '{contract.contract_id}'."
            )

        ts = time.time() if now is None else now
        sanitized_inputs, stripped_fields = negotiator.validate_inputs(
            contract, inputs, redact_extra=True, now=ts
        )

        self._authorize_actions(
            action_types=allowed_action_types,
            task_instance_id=task_instance_id,
            parameters=sanitized_inputs,
            side="outbound",
        )

        seq = self._outbound_seq.get(target_gateway_did, 0) + 1
        self._outbound_seq[target_gateway_did] = seq

        delegation = CrossOrgDelegation(
            contract_id=contract.contract_id,
            source_did=self.did,
            target_did=target_gateway_did,
            source_tenant=self.tenant_id,
            target_tenant=contract.executing_tenant,
            task_instance_id=task_instance_id,
            allowed_action_types=list(allowed_action_types),
            sanitized_inputs=sanitized_inputs,
            context_merkle_root=context_merkle_root,
            sequence_number=seq,
            issued_at=ts,
            expires_at=ts + self.ttl_seconds,
        )
        delegation.cryptographic_token = _hmac_token(
            delegation.canonical_payload(), self._signing_secret
        )
        self._audit_log.append(
            {
                "event": "outbound_dispatch",
                "delegation_id": delegation.delegation_id,
                "target_did": target_gateway_did,
                "stripped_fields": stripped_fields,
                "timestamp": ts,
            }
        )
        return delegation, stripped_fields

    def accept_delegation(
        self,
        delegation: CrossOrgDelegation,
        *,
        source_secret: str,
        now: float | None = None,
    ) -> CrossOrgDelegation:
        """Verify peer DID, TTL, nonce/sequence replay guard, signature, and reciprocal firewall."""
        validate_did(delegation.source_did)
        validate_did(delegation.target_did)

        if self.is_quarantined(delegation.source_did):
            raise PeerQuarantinedError(
                f"Peer '{delegation.source_did}' is quarantined due to security violations."
            )

        if delegation.target_did != self.did or delegation.target_tenant != self.tenant_id:
            self._record_violation(delegation.source_did, "target_mismatch")
            raise ReciprocalAuthError("Delegation target does not match this gateway.")

        ts = time.time() if now is None else now
        if ts < delegation.issued_at or ts > delegation.expires_at:
            self._record_violation(delegation.source_did, "expired_delegation")
            raise DelegationExpiredError(
                f"Delegation '{delegation.delegation_id}' is outside its TTL window."
            )

        if delegation.nonce in self._seen_nonces:
            self._record_violation(delegation.source_did, "nonce_replay")
            raise ReplayAttackError(
                f"Nonce replay detected for delegation '{delegation.delegation_id}'."
            )

        last_seq = self._inbound_last_seq.get(delegation.source_did, 0)
        if delegation.sequence_number <= last_seq:
            self._record_violation(delegation.source_did, "sequence_replay")
            raise ReplayAttackError(
                f"Non-monotonic sequence {delegation.sequence_number} <= {last_seq}."
            )

        if not _verify_token(
            delegation.canonical_payload(), source_secret, delegation.cryptographic_token
        ):
            self._record_violation(delegation.source_did, "invalid_signature")
            raise ReciprocalAuthError("Invalid source cryptographic token on delegation.")

        self._authorize_actions(
            action_types=delegation.allowed_action_types,
            task_instance_id=delegation.task_instance_id,
            parameters=delegation.sanitized_inputs,
            side="inbound",
        )

        # Record replay guards only after all authentication & firewall checks pass.
        self._seen_nonces.add(delegation.nonce)
        self._inbound_last_seq[delegation.source_did] = delegation.sequence_number
        delegation.reciprocal_signature = _hmac_token(
            delegation.canonical_payload() + b":" + delegation.cryptographic_token.encode("utf-8"),
            self._signing_secret,
        )
        self._audit_log.append(
            {
                "event": "inbound_accepted",
                "delegation_id": delegation.delegation_id,
                "source_did": delegation.source_did,
                "sequence_number": delegation.sequence_number,
                "timestamp": ts,
            }
        )
        return delegation

    def verify_reciprocal_receipt(self, delegation: CrossOrgDelegation, target_secret: str) -> bool:
        """Verify that the executing partner counter-signed the accepted delegation."""
        payload = (
            delegation.canonical_payload() + b":" + delegation.cryptographic_token.encode("utf-8")
        )
        return _verify_token(payload, target_secret, delegation.reciprocal_signature)

    @property
    def audit_log(self) -> list[dict[str, Any]]:
        return list(self._audit_log)
