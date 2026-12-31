"""Phase 18 Multi-Organization Federation & Self-Healing Mesh API routes."""

from __future__ import annotations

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
from atlas_mesh.discovery import (
    ByzantineQuorumError,
    MeshError,
    MeshNodeInfo,
    MeshNodeStatus,
    NoHealthyPeerError,
    SelfHealingMesh,
    StaleFencingTokenError,
    SybilLimitExceededError,
)
from fastapi import APIRouter, Header, HTTPException, status
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/v1", tags=["Federation & Mesh"])

# Process-local Phase 18 coordinators
contract_negotiator = ContractNegotiator()
mesh_registry = SelfHealingMesh()
lineage_ledger = BlindedMerkleLineage(organization_id="org_local")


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
    req: ProposeContractRequest,
    x_initiator_secret: str = Header(default=""),
) -> FederatedTaskContract:
    """Create and sign a new cross-organization federated task contract proposal."""
    if not x_initiator_secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Header X-Initiator-Secret is required to sign the contract proposal.",
        )
    try:
        return contract_negotiator.propose(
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


@router.get("/federation/contracts", response_model=list[FederatedTaskContract])
def list_contracts(tenant_id: str | None = None) -> list[FederatedTaskContract]:
    """List federated task contracts, optionally filtered by participating tenant."""
    return contract_negotiator.list_contracts(tenant_id=tenant_id)


@router.get("/federation/contracts/{contract_id}", response_model=FederatedTaskContract)
def get_contract(contract_id: str) -> FederatedTaskContract:
    """Fetch a single federated task contract by ID."""
    contract = contract_negotiator.get(contract_id)
    if contract is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Contract '{contract_id}' not found."
        )
    return contract


@router.post(
    "/federation/contracts/{contract_id}/countersign", response_model=FederatedTaskContract
)
def countersign_contract(
    contract_id: str,
    x_initiator_secret: str = Header(default=""),
    x_executor_secret: str = Header(default=""),
) -> FederatedTaskContract:
    """Verify initiator signature and counter-sign as executing tenant."""
    contract = contract_negotiator.get(contract_id)
    if contract is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Contract '{contract_id}' not found."
        )
    try:
        return contract_negotiator.countersign(
            contract,
            initiator_secret=x_initiator_secret,
            executor_secret=x_executor_secret,
        )
    except (ContractSignatureError, ContractExpiredError) as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ContractStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/federation/contracts/{contract_id}/activate", response_model=FederatedTaskContract)
def activate_contract(
    contract_id: str,
    x_initiator_secret: str = Header(default=""),
    x_executor_secret: str = Header(default=""),
) -> FederatedTaskContract:
    """Activate a dual-signed federated task contract."""
    contract = contract_negotiator.get(contract_id)
    if contract is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Contract '{contract_id}' not found."
        )
    try:
        return contract_negotiator.activate(
            contract,
            initiator_secret=x_initiator_secret,
            executor_secret=x_executor_secret,
        )
    except (ContractSignatureError, ContractExpiredError) as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ContractStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/mesh/peers", response_model=MeshNodeInfo)
def register_mesh_peer(req: RegisterMeshNodeRequest) -> MeshNodeInfo:
    """Enroll a worker node into the self-healing agent mesh."""
    node = MeshNodeInfo(
        node_id=req.node_id,
        tenant_id=req.tenant_id,
        endpoint=req.endpoint,
        capabilities=req.capabilities,
        max_concurrency=req.max_concurrency,
    )
    try:
        return mesh_registry.register_node(node)
    except SybilLimitExceededError as exc:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from exc


@router.get("/mesh/peers", response_model=list[MeshNodeInfo])
def list_mesh_peers(status_filter: MeshNodeStatus | None = None) -> list[MeshNodeInfo]:
    """List mesh worker nodes and their current health status."""
    return mesh_registry.list_nodes(status=status_filter)


@router.post("/mesh/peers/{node_id}/heartbeat", response_model=MeshNodeInfo)
def heartbeat_mesh_peer(node_id: str) -> MeshNodeInfo:
    """Record a gossip heartbeat for an enrolled mesh peer."""
    try:
        return mesh_registry.record_heartbeat(node_id)
    except MeshError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/mesh/probe")
def trigger_mesh_probe() -> dict[str, Any]:
    """Run a gossip health probe, retiring dead peers and migrating in-flight tasks."""
    return mesh_registry.run_gossip_probe()


@router.post("/mesh/tasks")
def assign_mesh_task(req: AssignMeshTaskRequest) -> dict[str, Any]:
    """Assign a task to the least-loaded healthy capable node."""
    try:
        lease = mesh_registry.assign_task(req.task_id, req.required_capabilities)
        return lease.model_dump()
    except NoHealthyPeerError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


@router.post("/mesh/tasks/{task_id}/commit")
def commit_mesh_task(task_id: str, req: CommitMeshTaskRequest) -> dict[str, Any]:
    """Commit task completion guarded by monotonic fencing token."""
    try:
        lease = mesh_registry.commit_task_result(task_id, req.node_id, req.fencing_token)
        return {"committed": True, "task_id": lease.task_id, "fencing_token": lease.fencing_token}
    except StaleFencingTokenError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except MeshError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/mesh/quorum/verify")
def verify_bft_quorum(req: QuorumVoteRequest) -> dict[str, Any]:
    """Evaluate a Byzantine fault-tolerant coordinator quorum vote."""
    try:
        return mesh_registry.verify_byzantine_quorum(
            req.votes, total_coordinators=req.total_coordinators
        )
    except ByzantineQuorumError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/federation/lineage/decisions")
def record_blinded_decision(req: RecordLineageDecisionRequest) -> dict[str, Any]:
    """Commit a decision payload as a salted blinded Merkle leaf."""
    node = lineage_ledger.record_decision(
        tenant_id=req.tenant_id,
        blinded_label=req.blinded_label,
        internal_payload=req.internal_payload,
    )
    return node.model_dump()


@router.post("/federation/lineage/export", response_model=BlindedLineageBundle)
def export_blinded_lineage(x_lineage_secret: str = Header(default="")) -> BlindedLineageBundle:
    """Export a signed blinded Merkle lineage bundle containing zero raw private payloads."""
    if not x_lineage_secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Header X-Lineage-Secret is required to sign the lineage bundle.",
        )
    return lineage_ledger.export_redacted_bundle(signing_secret=x_lineage_secret)
