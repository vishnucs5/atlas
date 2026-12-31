"""ATLAS Phase 18 Blinded Merkle Lineage (M18.4).

Produces privacy-preserving cross-organization compliance proofs: internal
reasoning payloads are committed via salted SHA-256 hashes inside a binary
Merkle tree so third-party auditors can verify integrity and selective
disclosures without exposing proprietary internal logic.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
import uuid
from typing import Any

from pydantic import BaseModel, Field


def _hash_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _compute_commitment(payload: Any, salt: str) -> str:
    return _hash_hex(salt.encode("utf-8") + b"|" + _canonical_json(payload))


def _combine_hashes(left: str, right: str) -> str:
    return _hash_hex(f"{left}:{right}".encode())


class BlindedLineageNode(BaseModel):
    """Publicly shareable commitment node containing zero raw internal reasoning."""

    node_id: str = Field(default_factory=lambda: f"lin_{uuid.uuid4().hex[:12]}")
    tenant_id: str
    blinded_label: str
    salted_commitment: str
    timestamp: float = Field(default_factory=time.time)


class MerkleProofStep(BaseModel):
    """Single sibling hash step along a Merkle inclusion path."""

    sibling_hash: str
    position: str  # "left" or "right"


class MerkleInclusionProof(BaseModel):
    """Verifiable proof that a blinded commitment is included in a signed Merkle root."""

    node_id: str
    leaf_hash: str
    root_hash: str
    steps: list[MerkleProofStep] = Field(default_factory=list)


class BlindedLineageBundle(BaseModel):
    """Redacted cross-organization compliance bundle safe for partner/auditor export."""

    bundle_id: str = Field(default_factory=lambda: f"bln_{uuid.uuid4().hex[:12]}")
    organization_id: str
    root_hash: str
    node_count: int
    nodes: list[BlindedLineageNode]
    root_signature: str
    exported_at: float = Field(default_factory=time.time)


class BlindedMerkleLineage:
    """Maintains blinded decision commitments and generates verifiable inclusion proofs."""

    def __init__(self, *, organization_id: str) -> None:
        self.organization_id = organization_id
        self._nodes: list[BlindedLineageNode] = []
        # Salts and raw payloads remain strictly private inside this tenant's process.
        self._private_secrets: dict[str, tuple[str, Any]] = {}

    def record_decision(
        self,
        *,
        tenant_id: str,
        blinded_label: str,
        internal_payload: Any,
        salt: str | None = None,
    ) -> BlindedLineageNode:
        """Commit an internal decision using a fresh CSPRNG salt."""
        node_salt = salt or secrets.token_hex(16)
        commitment = _compute_commitment(internal_payload, node_salt)
        node = BlindedLineageNode(
            tenant_id=tenant_id,
            blinded_label=blinded_label,
            salted_commitment=commitment,
        )
        self._nodes.append(node)
        self._private_secrets[node.node_id] = (node_salt, internal_payload)
        return node

    def _levels(self) -> list[list[str]]:
        if not self._nodes:
            return [[_hash_hex(b"ATLAS_EMPTY_LINEAGE")]]
        current = [n.salted_commitment for n in self._nodes]
        levels: list[list[str]] = [current]
        while len(current) > 1:
            next_level: list[str] = []
            for idx in range(0, len(current), 2):
                left = current[idx]
                right = current[idx + 1] if idx + 1 < len(current) else left
                next_level.append(_combine_hashes(left, right))
            levels.append(next_level)
            current = next_level
        return levels

    def compute_root(self) -> str:
        """Return the deterministic SHA-256 Merkle root over all blinded commitments."""
        return self._levels()[-1][0]

    def generate_inclusion_proof(self, node_id: str) -> MerkleInclusionProof:
        """Build a sibling-path inclusion proof for a committed node."""
        idx = next((i for i, n in enumerate(self._nodes) if n.node_id == node_id), None)
        if idx is None:
            raise KeyError(f"Blinded lineage node '{node_id}' not found.")

        levels = self._levels()
        steps: list[MerkleProofStep] = []
        cursor = idx
        for level in levels[:-1]:
            if cursor % 2 == 0:
                sibling = level[cursor + 1] if cursor + 1 < len(level) else level[cursor]
                steps.append(MerkleProofStep(sibling_hash=sibling, position="right"))
            else:
                sibling = level[cursor - 1]
                steps.append(MerkleProofStep(sibling_hash=sibling, position="left"))
            cursor //= 2

        return MerkleInclusionProof(
            node_id=node_id,
            leaf_hash=self._nodes[idx].salted_commitment,
            root_hash=levels[-1][0],
            steps=steps,
        )

    def create_selective_disclosure(self, node_id: str) -> dict[str, Any]:
        """Reveal a single decision payload + salt for audit without exposing siblings."""
        if node_id not in self._private_secrets:
            raise KeyError(f"Private payload for node '{node_id}' not available.")
        salt, payload = self._private_secrets[node_id]
        proof = self.generate_inclusion_proof(node_id)
        return {
            "node_id": node_id,
            "payload": payload,
            "salt": salt,
            "proof": proof,
        }

    def export_redacted_bundle(self, *, signing_secret: str) -> BlindedLineageBundle:
        """Export a signed bundle containing ONLY blinded commitments (zero private text)."""
        if not signing_secret:
            raise ValueError("Signing secret is required to export a lineage bundle.")
        root = self.compute_root()
        sig_payload = f"{self.organization_id}:{root}:{len(self._nodes)}".encode()
        signature = hmac.new(
            signing_secret.encode("utf-8"), sig_payload, hashlib.sha256
        ).hexdigest()
        return BlindedLineageBundle(
            organization_id=self.organization_id,
            root_hash=root,
            node_count=len(self._nodes),
            nodes=[n.model_copy(deep=True) for n in self._nodes],
            root_signature=f"hmac_sha256:{signature}",
        )

    @staticmethod
    def verify_inclusion_proof(proof: MerkleInclusionProof) -> bool:
        """Independently verify that a blinded leaf hashes up to the claimed root."""
        current = proof.leaf_hash
        for step in proof.steps:
            if step.position == "right":
                current = _combine_hashes(current, step.sibling_hash)
            elif step.position == "left":
                current = _combine_hashes(step.sibling_hash, current)
            else:
                return False
        return hmac.compare_digest(current, proof.root_hash)

    @staticmethod
    def verify_selective_disclosure(
        *,
        payload: Any,
        salt: str,
        proof: MerkleInclusionProof,
        node_id: str | None = None,
    ) -> bool:
        """Verify both commitment opening and Merkle inclusion for a single disclosed node."""
        if node_id is not None and proof.node_id != node_id:
            return False
        expected_leaf = _compute_commitment(payload, salt)
        if not hmac.compare_digest(expected_leaf, proof.leaf_hash):
            return False
        return BlindedMerkleLineage.verify_inclusion_proof(proof)

    @staticmethod
    def verify_bundle_signature(bundle: BlindedLineageBundle, *, signing_secret: str) -> bool:
        """Verify the HMAC signature and root integrity of an exported blinded bundle."""
        if not signing_secret or not bundle.root_signature:
            return False
        sig_payload = f"{bundle.organization_id}:{bundle.root_hash}:{bundle.node_count}".encode()
        expected = hmac.new(signing_secret.encode("utf-8"), sig_payload, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(f"hmac_sha256:{expected}", bundle.root_signature):
            return False
        if bundle.node_count != len(bundle.nodes):
            return False
        # Recompute Merkle root from exported blinded nodes to catch any tampering.
        if not bundle.nodes:
            recomputed = _hash_hex(b"ATLAS_EMPTY_LINEAGE")
        else:
            level = [n.salted_commitment for n in bundle.nodes]
            while len(level) > 1:
                next_level: list[str] = []
                for idx in range(0, len(level), 2):
                    left = level[idx]
                    right = level[idx + 1] if idx + 1 < len(level) else left
                    next_level.append(_combine_hashes(left, right))
                level = next_level
            recomputed = level[0]
        return hmac.compare_digest(recomputed, bundle.root_hash)
