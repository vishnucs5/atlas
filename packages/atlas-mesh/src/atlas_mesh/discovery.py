"""Self-healing gossip discovery, failover migration, and Byzantine quorum containment."""

from __future__ import annotations

import hashlib
import json
import time
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class MeshError(Exception):
    """Base exception for self-healing mesh operations."""


class SybilLimitExceededError(MeshError):
    """Raised when a tenant exceeds its allowed concurrent mesh node enrollment cap."""


class NoHealthyPeerError(MeshError):
    """Raised when no healthy capable node is available to execute or migrate a task."""


class StaleFencingTokenError(MeshError):
    """Raised when a stale or retired worker attempts to mutate task state."""


class ByzantineQuorumError(MeshError):
    """Raised when a multi-party coordinator vote fails to reach a Byzantine-safe quorum."""


class MeshNodeStatus(StrEnum):
    """Identity and health state of a worker node in the self-healing agent mesh."""

    HEALTHY = "HEALTHY"
    SUSPECT = "SUSPECT"
    DEGRADED = "DEGRADED"
    DEAD = "DEAD"


class MeshNodeInfo(BaseModel):
    """Identity and telemetry of a worker node in the self-healing agent mesh."""

    node_id: str
    tenant_id: str
    endpoint: str
    capabilities: list[str] = Field(default_factory=list)
    status: MeshNodeStatus = MeshNodeStatus.HEALTHY
    last_heartbeat: float = Field(default_factory=time.time)
    missed_heartbeats: int = 0
    active_tasks: int = 0
    max_concurrency: int = Field(default=10, ge=1)


class MeshTaskLease(BaseModel):
    """Monotonically fenced task assignment on a mesh node."""

    task_id: str
    node_id: str
    fencing_token: int = Field(ge=1)
    required_capabilities: list[str] = Field(default_factory=list)
    assigned_at: float = Field(default_factory=time.time)


class SelfHealingMesh:
    """Manages gossip heartbeats, automatic task failover, and BFT quorum verification."""

    def __init__(
        self,
        *,
        heartbeat_timeout_seconds: float = 10.0,
        max_missed_heartbeats: int = 3,
        max_nodes_per_tenant: int = 50,
    ) -> None:
        self.heartbeat_timeout_seconds = heartbeat_timeout_seconds
        self.max_missed_heartbeats = max_missed_heartbeats
        self.max_nodes_per_tenant = max_nodes_per_tenant

        self._nodes: dict[str, MeshNodeInfo] = {}
        self._leases: dict[str, MeshTaskLease] = {}
        self._fencing_counter: int = 0
        self._events: list[dict[str, Any]] = []

    def register_node(
        self,
        node: MeshNodeInfo,
        *,
        now: float | None = None,
    ) -> MeshNodeInfo:
        """Enroll a mesh node while enforcing per-tenant Sybil enrollment caps."""
        if node.node_id not in self._nodes:
            tenant_count = sum(1 for n in self._nodes.values() if n.tenant_id == node.tenant_id)
            if tenant_count >= self.max_nodes_per_tenant:
                raise SybilLimitExceededError(
                    f"Tenant '{node.tenant_id}' reached mesh cap of {self.max_nodes_per_tenant} nodes."
                )
        ts = time.time() if now is None else now
        node.last_heartbeat = ts
        node.missed_heartbeats = 0
        node.status = MeshNodeStatus.HEALTHY
        self._nodes[node.node_id] = node
        return node

    def record_heartbeat(
        self,
        node_id: str,
        *,
        status: MeshNodeStatus = MeshNodeStatus.HEALTHY,
        now: float | None = None,
    ) -> MeshNodeInfo:
        """Record a gossip heartbeat from a live node and reset missed count."""
        node = self._nodes.get(node_id)
        if node is None:
            raise MeshError(f"Unknown mesh node '{node_id}'.")
        if status == MeshNodeStatus.DEAD:
            node.status = MeshNodeStatus.DEAD
            return node
        node.last_heartbeat = time.time() if now is None else now
        node.missed_heartbeats = 0
        node.status = status
        return node

    def _select_peer(
        self,
        required_capabilities: list[str],
        *,
        exclude_node_id: str | None = None,
    ) -> MeshNodeInfo | None:
        required = set(required_capabilities)
        candidates = [
            n
            for n in self._nodes.values()
            if n.node_id != exclude_node_id
            and n.status == MeshNodeStatus.HEALTHY
            and n.active_tasks < n.max_concurrency
            and required.issubset(set(n.capabilities))
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda n: (n.active_tasks / n.max_concurrency, n.node_id))
        return candidates[0]

    def assign_task(
        self,
        task_id: str,
        required_capabilities: list[str] | None = None,
        *,
        now: float | None = None,
    ) -> MeshTaskLease:
        """Assign a task to the least-loaded healthy capable node with a new fencing token."""
        caps = list(required_capabilities or [])
        target = self._select_peer(caps)
        if target is None:
            raise NoHealthyPeerError(
                f"No healthy mesh node available with capabilities {sorted(caps)}."
            )
        self._fencing_counter += 1
        lease = MeshTaskLease(
            task_id=task_id,
            node_id=target.node_id,
            fencing_token=self._fencing_counter,
            required_capabilities=caps,
            assigned_at=time.time() if now is None else now,
        )
        self._leases[task_id] = lease
        target.active_tasks += 1
        return lease

    def run_gossip_probe(self, *, now: float | None = None) -> dict[str, Any]:
        """Probe all nodes, retire peers after missed heartbeats, and migrate in-flight tasks."""
        ts = time.time() if now is None else now
        retired: list[str] = []
        migrated: list[dict[str, Any]] = []
        orphaned: list[str] = []

        for node in list(self._nodes.values()):
            if node.status == MeshNodeStatus.DEAD:
                continue
            elapsed = ts - node.last_heartbeat
            if elapsed >= self.heartbeat_timeout_seconds:
                node.missed_heartbeats += 1
                if node.missed_heartbeats >= self.max_missed_heartbeats:
                    node.status = MeshNodeStatus.DEAD
                    retired.append(node.node_id)
                else:
                    node.status = MeshNodeStatus.SUSPECT

        for node_id in retired:
            affected = [lease for lease in self._leases.values() if lease.node_id == node_id]
            for old_lease in affected:
                self._nodes[node_id].active_tasks = max(0, self._nodes[node_id].active_tasks - 1)
                replacement = self._select_peer(
                    old_lease.required_capabilities, exclude_node_id=node_id
                )
                if replacement is None:
                    orphaned.append(old_lease.task_id)
                    continue
                self._fencing_counter += 1
                new_lease = MeshTaskLease(
                    task_id=old_lease.task_id,
                    node_id=replacement.node_id,
                    fencing_token=self._fencing_counter,
                    required_capabilities=old_lease.required_capabilities,
                    assigned_at=ts,
                )
                self._leases[old_lease.task_id] = new_lease
                replacement.active_tasks += 1
                event = {
                    "event": "task_migrated",
                    "task_id": old_lease.task_id,
                    "from_node": node_id,
                    "to_node": replacement.node_id,
                    "old_fencing_token": old_lease.fencing_token,
                    "new_fencing_token": new_lease.fencing_token,
                    "timestamp": ts,
                }
                migrated.append(event)
                self._events.append(event)

        return {"retired": retired, "migrated": migrated, "orphaned": orphaned}

    def commit_task_result(self, task_id: str, node_id: str, fencing_token: int) -> MeshTaskLease:
        """Accept a task completion only if node and fencing token match the current lease."""
        lease = self._leases.get(task_id)
        if lease is None:
            raise MeshError(f"Unknown task lease '{task_id}'.")
        if lease.node_id != node_id or lease.fencing_token != fencing_token:
            raise StaleFencingTokenError(
                f"Rejected stale commit for '{task_id}' from '{node_id}' "
                f"(token {fencing_token} != active {lease.fencing_token})."
            )
        node = self._nodes.get(node_id)
        if node is not None:
            node.active_tasks = max(0, node.active_tasks - 1)
        del self._leases[task_id]
        return lease

    @staticmethod
    def verify_byzantine_quorum(
        votes: dict[str, Any],
        *,
        total_coordinators: int,
    ) -> dict[str, Any]:
        """Verify BFT quorum tolerating up to f = floor((n - 1) / 3) malicious nodes.

        Requires strictly more than ``2 * n / 3`` matching canonical votes
        (i.e. ``2 * f + 1`` agreement for ``n = 3f + 1``).
        """
        if total_coordinators < 1:
            raise ByzantineQuorumError("Total coordinators must be at least 1.")
        max_faulty = (total_coordinators - 1) // 3
        required = (2 * total_coordinators) // 3 + 1

        tallies: dict[str, tuple[int, Any]] = {}
        for vote_value in votes.values():
            digest = hashlib.sha256(
                json.dumps(vote_value, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            count, sample = tallies.get(digest, (0, vote_value))
            tallies[digest] = (count + 1, sample)

        if not tallies:
            raise ByzantineQuorumError("No coordinator votes submitted.")

        best_digest, (best_count, winning_value) = max(tallies.items(), key=lambda item: item[1][0])
        if best_count < required:
            raise ByzantineQuorumError(
                f"Byzantine quorum not reached: {best_count}/{total_coordinators} "
                f"(required {required}, f={max_faulty})."
            )
        return {
            "quorum_reached": True,
            "decision_hash": best_digest,
            "decision": winning_value,
            "agreeing_votes": best_count,
            "total_coordinators": total_coordinators,
            "required_votes": required,
            "max_byzantine_faults": max_faulty,
        }

    def list_nodes(self, *, status: MeshNodeStatus | None = None) -> list[MeshNodeInfo]:
        nodes = list(self._nodes.values())
        if status is not None:
            nodes = [n for n in nodes if n.status == status]
        return sorted(nodes, key=lambda n: n.node_id)

    def get_lease(self, task_id: str) -> MeshTaskLease | None:
        return self._leases.get(task_id)

    @property
    def events(self) -> list[dict[str, Any]]:
        return list(self._events)
