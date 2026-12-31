"""ATLAS Phase 18 Self-Healing Agent Mesh (M18.3)."""

from atlas_mesh.discovery import (
    ByzantineQuorumError,
    MeshError,
    MeshNodeInfo,
    MeshNodeStatus,
    MeshTaskLease,
    NoHealthyPeerError,
    SelfHealingMesh,
    StaleFencingTokenError,
    SybilLimitExceededError,
)

__version__ = "0.18.0"

__all__ = [
    "MeshError",
    "SybilLimitExceededError",
    "NoHealthyPeerError",
    "StaleFencingTokenError",
    "ByzantineQuorumError",
    "MeshNodeStatus",
    "MeshNodeInfo",
    "MeshTaskLease",
    "SelfHealingMesh",
]
