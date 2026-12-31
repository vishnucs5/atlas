"""Phase 18 Multi-Organization Federation & Self-Healing Mesh API routes."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from typing import Any

from atlas_federation.contract import (
    ContractExpiredError,
    ContractNegotiator,
    ContractSignatureError,
    ContractStateError,
    ContractValidationError,
    FederatedTaskContract,
)
from atlas_federation.lineage import BlindedLineageBundle, BlindedMerkleLineage
from atlas_federation.storage import FederationMeshStorage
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
from atlas_observability import get_logger
from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel, Field

logger = get_logger("atlas.api.federation")

router = APIRouter(prefix="/api/v1", tags=["Federation & Mesh"])

DEFAULT_LINEAGE_ORGANIZATION_ID = "org_local"

_APP_INIT_LOCK = threading.Lock()


@dataclass
class _FederationState:
    """App-scoped durable storage and hydrated Phase 18 coordinators."""

    storage: FederationMeshStorage
    contract_negotiator: ContractNegotiator
    mesh_registry: SelfHealingMesh
    lineage_ledger: BlindedMerkleLineage
    lock: threading.Lock = field(default_factory=threading.Lock)


def _get_app_lock(app_state: Any) -> threading.Lock:
    """Return a stable per-app threading lock, creating it atomically if absent."""
    lock = getattr(app_state, "federation_state_lock", None)
    if lock is None:
        with _APP_INIT_LOCK:
            lock = getattr(app_state, "federation_state_lock", None)
            if lock is None:
                lock = threading.Lock()
                app_state.federation_state_lock = lock
    return lock


def _mesh_peer_payload(node: MeshNodeInfo) -> dict[str, Any]:
    return {
        "node_id": node.node_id,
        "tenant_id": node.tenant_id,
        "endpoint": node.endpoint,
        "capabilities": list(node.capabilities),
        "status": node.status.value,
        "last_heartbeat": node.last_heartbeat,
        "missed_heartbeats": node.missed_heartbeats,
        "active_tasks": node.active_tasks,
        "max_concurrency": node.max_concurrency,
    }


def _mesh_lease_payload(lease: MeshTaskLease) -> dict[str, Any]:
    return {
        "task_id": lease.task_id,
        "node_id": lease.node_id,
        "fencing_token": lease.fencing_token,
        "required_capabilities": list(lease.required_capabilities),
        "assigned_at": lease.assigned_at,
    }


def _persist_mesh_peer(storage: FederationMeshStorage, node: MeshNodeInfo) -> None:
    """Persist the full health and load state of a mesh peer node."""
    storage.save_mesh_peer(**_mesh_peer_payload(node))


def _persist_mesh_lease(storage: FederationMeshStorage, lease: MeshTaskLease) -> None:
    """Persist a monotonically fenced mesh task lease."""
    storage.save_mesh_lease(**_mesh_lease_payload(lease))


def _commit_mesh_lease_persistence(
    storage: FederationMeshStorage,
    task_id: str,
    node: MeshNodeInfo | None,
) -> None:
    """Atomically remove a committed lease and update the owning peer's load state."""
    if node is None:
        storage.commit_mesh_lease(task_id)
    else:
        storage.commit_mesh_lease(
            task_id,
            node.node_id,
            active_tasks=node.active_tasks,
            last_heartbeat=node.last_heartbeat,
            missed_heartbeats=node.missed_heartbeats,
            status=node.status.value,
        )


def _load_federation_state(
    db_path: str,
    *,
    organization_id: str = DEFAULT_LINEAGE_ORGANIZATION_ID,
    state_lock: threading.Lock | None = None,
) -> _FederationState:
    """Initialize durable SQLite WAL storage and hydrate Phase 18 coordinators."""
    storage = FederationMeshStorage(db_path=db_path)
    try:
        negotiator = ContractNegotiator()
        for contract in storage.list_contracts():
            negotiator._contracts[contract.contract_id] = contract

        mesh = SelfHealingMesh()
        for row in storage.list_mesh_peers():
            node = MeshNodeInfo(
                node_id=str(row["node_id"]),
                tenant_id=str(row["tenant_id"]),
                endpoint=str(row["endpoint"]),
                capabilities=list(row["capabilities"]),  # type: ignore[arg-type]
                status=MeshNodeStatus(str(row["status"])),
                last_heartbeat=float(row["last_heartbeat"]),  # type: ignore[arg-type]
                missed_heartbeats=int(row["missed_heartbeats"]),  # type: ignore[arg-type]
                active_tasks=int(row["active_tasks"]),  # type: ignore[arg-type]
                max_concurrency=int(row["max_concurrency"]),  # type: ignore[arg-type]
            )
            mesh._nodes[node.node_id] = node

        max_active_lease_token = 0
        for lease_row in storage.list_mesh_leases():
            lease = MeshTaskLease(
                task_id=str(lease_row["task_id"]),
                node_id=str(lease_row["node_id"]),
                fencing_token=int(lease_row["fencing_token"]),  # type: ignore[arg-type]
                required_capabilities=list(lease_row["required_capabilities"]),  # type: ignore[arg-type]
                assigned_at=float(lease_row["assigned_at"]),  # type: ignore[arg-type]
            )
            mesh._leases[lease.task_id] = lease
            if lease.fencing_token > max_active_lease_token:
                max_active_lease_token = lease.fencing_token
        stored_counter = storage.get_fencing_counter()
        mesh._fencing_counter = max(stored_counter, max_active_lease_token)

        lineage = BlindedMerkleLineage(organization_id=organization_id)
        # Only blinded commitment nodes are persisted; salts and raw payloads stay ephemeral.
        lineage._nodes = list(storage.list_blinded_lineage_nodes(organization_id))

        return _FederationState(
            storage=storage,
            contract_negotiator=negotiator,
            mesh_registry=mesh,
            lineage_ledger=lineage,
            lock=state_lock if state_lock is not None else threading.Lock(),
        )
    except Exception as exc:
        logger.error(
            "Failed to initialize federation storage state",
            extra={"error_type": type(exc).__name__, "is_memory": db_path == ":memory:"},
        )
        storage.close()
        raise


def _get_state(request: Request) -> _FederationState:
    """Return app-scoped federation state, lazily initializing under a per-app lock."""
    app_state = request.app.state
    fed_state = getattr(app_state, "federation_state", None)
    if fed_state is not None:
        return fed_state
    state_lock = _get_app_lock(app_state)
    with state_lock:
        fed_state = getattr(app_state, "federation_state", None)
        if fed_state is None:
            db_path = (
                getattr(app_state, "federation_db_path", None)
                or os.getenv("ATLAS_FEDERATION_DB_PATH")
                or ":memory:"
            )
            org_id = (
                getattr(app_state, "federation_org_id", None)
                or os.getenv("ATLAS_FEDERATION_ORG_ID")
                or DEFAULT_LINEAGE_ORGANIZATION_ID
            )
            fed_state = _load_federation_state(
                db_path,
                organization_id=org_id,
                state_lock=state_lock,
            )
            app_state.federation_state = fed_state
        return fed_state


def _snapshot_mesh(
    mesh: SelfHealingMesh,
) -> tuple[dict[str, MeshNodeInfo], dict[str, MeshTaskLease], int]:
    """Capture a deep copy of in-memory mesh state for rollback on persistence failure."""
    nodes = {k: v.model_copy(deep=True) for k, v in mesh._nodes.items()}
    leases = {k: v.model_copy(deep=True) for k, v in mesh._leases.items()}
    return nodes, leases, mesh._fencing_counter


def _restore_mesh(
    mesh: SelfHealingMesh,
    snapshot: tuple[dict[str, MeshNodeInfo], dict[str, MeshTaskLease], int],
) -> None:
    """Restore in-memory mesh state from a snapshot."""
    nodes, leases, fencing_counter = snapshot
    mesh._nodes = nodes
    mesh._leases = leases
    mesh._fencing_counter = fencing_counter


class ProposeContractRequest(BaseModel):
    initiating_tenant: str
    executing_tenant: str
    task_type: str
    input_schema: dict[str, str] = Field(default_factory=dict)
    output_schema: dict[str, str] = Field(default_factory=dict)
    max_duration_seconds: float = Field(default=300.0, gt=0.0)
    sla_timeout_penalty_usd: float = Field(default=0.0, ge=0.0)
    validity_seconds: float = Field(default=3600.0, gt=0.0)


class RegisterMeshNodeRequest(BaseModel):
    node_id: str
    tenant_id: str
    endpoint: str
    capabilities: list[str] = Field(default_factory=list)
    max_concurrency: int = Field(default=10, ge=1)


class AssignMeshTaskRequest(BaseModel):
    task_id: str
    required_capabilities: list[str] = Field(default_factory=list)


class CommitMeshTaskRequest(BaseModel):
    node_id: str
    fencing_token: int = Field(ge=1)


class QuorumVoteRequest(BaseModel):
    votes: dict[str, Any]
    total_coordinators: int = Field(ge=1)


class RecordLineageDecisionRequest(BaseModel):
    tenant_id: str
    blinded_label: str
    internal_payload: Any


@router.post("/federation/contracts", response_model=FederatedTaskContract)
def propose_contract(
    request: Request,
    req: ProposeContractRequest,
    x_initiator_secret: str = Header(default=""),
) -> FederatedTaskContract:
    """Create and sign a new cross-organization federated task contract proposal."""
    if not x_initiator_secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Header X-Initiator-Secret is required to sign the contract proposal.",
        )
    state = _get_state(request)
    with state.lock:
        try:
            contract = state.contract_negotiator.propose(
                initiating_tenant=req.initiating_tenant,
                executing_tenant=req.executing_tenant,
                task_type=req.task_type,
                input_schema=req.input_schema,
                output_schema=req.output_schema,
                initiator_secret=x_initiator_secret,
                max_duration_seconds=req.max_duration_seconds,
                sla_timeout_penalty_usd=req.sla_timeout_penalty_usd,
                validity_seconds=req.validity_seconds,
            )
        except (ContractValidationError, ContractSignatureError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        try:
            state.storage.save_contract(contract)
        except Exception as exc:
            state.contract_negotiator._contracts.pop(contract.contract_id, None)
            logger.error(
                "Failed to persist proposed federation contract",
                extra={"contract_id": contract.contract_id, "error_type": type(exc).__name__},
            )
            raise
        return contract


@router.get("/federation/contracts", response_model=list[FederatedTaskContract])
def list_contracts(request: Request, tenant_id: str | None = None) -> list[FederatedTaskContract]:
    """List federated task contracts, optionally filtered by participating tenant."""
    state = _get_state(request)
    with state.lock:
        return state.contract_negotiator.list_contracts(tenant_id=tenant_id)


@router.get("/federation/contracts/{contract_id}", response_model=FederatedTaskContract)
def get_contract(request: Request, contract_id: str) -> FederatedTaskContract:
    """Fetch a single federated task contract by ID."""
    state = _get_state(request)
    with state.lock:
        contract = state.contract_negotiator.get(contract_id)
        if contract is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"Contract '{contract_id}' not found."
            )
        return contract


@router.post(
    "/federation/contracts/{contract_id}/countersign", response_model=FederatedTaskContract
)
def countersign_contract(
    request: Request,
    contract_id: str,
    x_initiator_secret: str = Header(default=""),
    x_executor_secret: str = Header(default=""),
) -> FederatedTaskContract:
    """Verify initiator signature and counter-sign as executing tenant."""
    state = _get_state(request)
    with state.lock:
        contract = state.contract_negotiator.get(contract_id)
        if contract is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"Contract '{contract_id}' not found."
            )
        previous = contract.model_copy(deep=True)
        try:
            updated = state.contract_negotiator.countersign(
                contract,
                initiator_secret=x_initiator_secret,
                executor_secret=x_executor_secret,
            )
        except (ContractSignatureError, ContractExpiredError) as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        except ContractStateError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        try:
            state.storage.save_contract(updated)
        except Exception as exc:
            state.contract_negotiator._contracts[contract_id] = previous
            logger.error(
                "Failed to persist countersigned federation contract",
                extra={"contract_id": contract_id, "error_type": type(exc).__name__},
            )
            raise
        return updated


@router.post("/federation/contracts/{contract_id}/activate", response_model=FederatedTaskContract)
def activate_contract(
    request: Request,
    contract_id: str,
    x_initiator_secret: str = Header(default=""),
    x_executor_secret: str = Header(default=""),
) -> FederatedTaskContract:
    """Activate a dual-signed federated task contract."""
    state = _get_state(request)
    with state.lock:
        contract = state.contract_negotiator.get(contract_id)
        if contract is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"Contract '{contract_id}' not found."
            )
        previous = contract.model_copy(deep=True)
        try:
            updated = state.contract_negotiator.activate(
                contract,
                initiator_secret=x_initiator_secret,
                executor_secret=x_executor_secret,
            )
        except (ContractSignatureError, ContractExpiredError) as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        except ContractStateError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        try:
            state.storage.save_contract(updated)
        except Exception as exc:
            state.contract_negotiator._contracts[contract_id] = previous
            logger.error(
                "Failed to persist activated federation contract",
                extra={"contract_id": contract_id, "error_type": type(exc).__name__},
            )
            raise
        return updated


@router.post("/mesh/peers", response_model=MeshNodeInfo)
def register_mesh_peer(request: Request, req: RegisterMeshNodeRequest) -> MeshNodeInfo:
    """Enroll a worker node into the self-healing agent mesh."""
    state = _get_state(request)
    with state.lock:
        node = MeshNodeInfo(
            node_id=req.node_id,
            tenant_id=req.tenant_id,
            endpoint=req.endpoint,
            capabilities=req.capabilities,
            max_concurrency=req.max_concurrency,
        )
        previous = state.mesh_registry._nodes.get(req.node_id)
        previous_copy = previous.model_copy(deep=True) if previous is not None else None
        try:
            registered = state.mesh_registry.register_node(node)
        except SybilLimitExceededError as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)
            ) from exc
        try:
            _persist_mesh_peer(state.storage, registered)
        except Exception as exc:
            if previous_copy is None:
                state.mesh_registry._nodes.pop(req.node_id, None)
            else:
                state.mesh_registry._nodes[req.node_id] = previous_copy
            logger.error(
                "Failed to persist registered mesh peer",
                extra={"node_id": req.node_id, "error_type": type(exc).__name__},
            )
            raise
        return registered


@router.get("/mesh/peers", response_model=list[MeshNodeInfo])
def list_mesh_peers(
    request: Request, status_filter: MeshNodeStatus | None = None
) -> list[MeshNodeInfo]:
    """List mesh worker nodes and their current health status."""
    state = _get_state(request)
    with state.lock:
        return state.mesh_registry.list_nodes(status=status_filter)


@router.post("/mesh/peers/{node_id}/heartbeat", response_model=MeshNodeInfo)
def heartbeat_mesh_peer(request: Request, node_id: str) -> MeshNodeInfo:
    """Record a gossip heartbeat for an enrolled mesh peer."""
    state = _get_state(request)
    with state.lock:
        previous = state.mesh_registry._nodes.get(node_id)
        previous_copy = previous.model_copy(deep=True) if previous is not None else None
        try:
            node = state.mesh_registry.record_heartbeat(node_id)
        except MeshError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        try:
            _persist_mesh_peer(state.storage, node)
        except Exception as exc:
            if previous_copy is not None:
                state.mesh_registry._nodes[node_id] = previous_copy
            logger.error(
                "Failed to persist mesh peer heartbeat",
                extra={"node_id": node_id, "error_type": type(exc).__name__},
            )
            raise
        return node


@router.post("/mesh/probe")
def trigger_mesh_probe(request: Request) -> dict[str, Any]:
    """Run a gossip health probe, retiring dead peers and migrating in-flight tasks."""
    state = _get_state(request)
    with state.lock:
        snapshot = _snapshot_mesh(state.mesh_registry)
        report = state.mesh_registry.run_gossip_probe()
        try:
            peer_payloads = [
                _mesh_peer_payload(node) for node in state.mesh_registry._nodes.values()
            ]
            lease_payloads = []
            for migrated in report["migrated"]:
                lease = state.mesh_registry.get_lease(migrated["task_id"])
                if lease is not None:
                    lease_payloads.append(_mesh_lease_payload(lease))
            state.storage.atomic_update(
                peers=peer_payloads,
                leases=lease_payloads,
                fencing_counter=state.mesh_registry._fencing_counter,
            )
        except Exception as exc:
            _restore_mesh(state.mesh_registry, snapshot)
            logger.error(
                "Failed to persist mesh probe updates",
                extra={"error_type": type(exc).__name__},
            )
            raise
        return report


@router.post("/mesh/tasks")
def assign_mesh_task(request: Request, req: AssignMeshTaskRequest) -> dict[str, Any]:
    """Assign a task to the least-loaded healthy capable node."""
    state = _get_state(request)
    with state.lock:
        snapshot = _snapshot_mesh(state.mesh_registry)
        try:
            lease = state.mesh_registry.assign_task(req.task_id, req.required_capabilities)
        except NoHealthyPeerError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
            ) from exc
        try:
            # Lease write runs first so a stale-token rejection never mutates peer load in SQLite.
            _persist_mesh_lease(state.storage, lease)
            target = state.mesh_registry._nodes[lease.node_id]
            _persist_mesh_peer(state.storage, target)
        except ValueError as exc:
            _restore_mesh(state.mesh_registry, snapshot)
            logger.warning(
                "Rejected mesh task lease persistence due to stale fencing token",
                extra={"task_id": req.task_id, "error_type": type(exc).__name__},
            )
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except Exception as exc:
            _restore_mesh(state.mesh_registry, snapshot)
            logger.error(
                "Failed to persist mesh task assignment",
                extra={"task_id": req.task_id, "error_type": type(exc).__name__},
            )
            raise
        return lease.model_dump()


@router.post("/mesh/tasks/{task_id}/commit")
def commit_mesh_task(request: Request, task_id: str, req: CommitMeshTaskRequest) -> dict[str, Any]:
    """Commit task completion guarded by monotonic fencing token."""
    state = _get_state(request)
    with state.lock:
        snapshot = _snapshot_mesh(state.mesh_registry)
        try:
            lease = state.mesh_registry.commit_task_result(task_id, req.node_id, req.fencing_token)
        except StaleFencingTokenError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except MeshError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        try:
            node = state.mesh_registry._nodes.get(req.node_id)
            _commit_mesh_lease_persistence(state.storage, task_id, node)
        except Exception as exc:
            _restore_mesh(state.mesh_registry, snapshot)
            logger.error(
                "Failed to persist mesh task commit",
                extra={"task_id": task_id, "error_type": type(exc).__name__},
            )
            raise
        return {
            "committed": True,
            "task_id": lease.task_id,
            "fencing_token": lease.fencing_token,
        }


@router.post("/mesh/quorum/verify")
def verify_bft_quorum(req: QuorumVoteRequest) -> dict[str, Any]:
    """Evaluate a Byzantine fault-tolerant coordinator quorum vote."""
    try:
        return SelfHealingMesh.verify_byzantine_quorum(
            req.votes, total_coordinators=req.total_coordinators
        )
    except ByzantineQuorumError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/federation/lineage/decisions")
def record_blinded_decision(request: Request, req: RecordLineageDecisionRequest) -> dict[str, Any]:
    """Commit a decision payload as a salted blinded Merkle leaf."""
    state = _get_state(request)
    with state.lock:
        node = state.lineage_ledger.record_decision(
            tenant_id=req.tenant_id,
            blinded_label=req.blinded_label,
            internal_payload=req.internal_payload,
        )
        try:
            state.storage.save_blinded_lineage_node(state.lineage_ledger.organization_id, node)
        except Exception as exc:
            state.lineage_ledger._nodes = [
                n for n in state.lineage_ledger._nodes if n.node_id != node.node_id
            ]
            state.lineage_ledger._private_secrets.pop(node.node_id, None)
            logger.error(
                "Failed to persist blinded lineage node",
                extra={"node_id": node.node_id, "error_type": type(exc).__name__},
            )
            raise
        return node.model_dump()


@router.post("/federation/lineage/export", response_model=BlindedLineageBundle)
def export_blinded_lineage(
    request: Request, x_lineage_secret: str = Header(default="")
) -> BlindedLineageBundle:
    """Export a signed blinded Merkle lineage bundle containing zero raw private payloads."""
    if not x_lineage_secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Header X-Lineage-Secret is required to sign the lineage bundle.",
        )
    state = _get_state(request)
    with state.lock:
        return state.lineage_ledger.export_redacted_bundle(signing_secret=x_lineage_secret)
