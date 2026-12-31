"""CLI commands for Phase 18 Multi-Organization Federation & Self-Healing Agent Mesh."""

from __future__ import annotations

import json
import os
import sys
from typing import Any

from atlas_federation.contract import ContractNegotiator, FederationContractError
from atlas_mesh.discovery import MeshError, MeshNodeInfo, SelfHealingMesh

# Process-level default coordinators (override in tests via monkeypatch).
_negotiator = ContractNegotiator()
_mesh = SelfHealingMesh()


def _get_negotiator() -> ContractNegotiator:
    return _negotiator


def _get_mesh() -> SelfHealingMesh:
    return _mesh


def run_federation_contract_propose(
    *,
    initiating_tenant: str,
    executing_tenant: str,
    task_type: str,
    input_schema_json: str = "{}",
    output_schema_json: str = "{}",
    max_duration_seconds: float = 300.0,
    sla_penalty_usd: float = 0.0,
) -> int:
    """Propose and sign a new cross-organization federated task contract."""
    secret = os.environ.get("ATLAS_FEDERATION_SECRET", "")
    if not secret:
        sys.stderr.write(
            "Error: ATLAS_FEDERATION_SECRET environment variable is required to sign contracts.\n"
        )
        return 1
    try:
        input_schema: dict[str, str] = json.loads(input_schema_json)
        output_schema: dict[str, str] = json.loads(output_schema_json)
        contract = _get_negotiator().propose(
            initiating_tenant=initiating_tenant,
            executing_tenant=executing_tenant,
            task_type=task_type,
            input_schema=input_schema,
            output_schema=output_schema,
            initiator_secret=secret,
            max_duration_seconds=max_duration_seconds,
            sla_timeout_penalty_usd=sla_penalty_usd,
        )
    except (json.JSONDecodeError, FederationContractError) as exc:
        sys.stderr.write(f"Error proposing contract: {exc}\n")
        return 1

    print(f"Contract proposed: {contract.contract_id} [{contract.status}]")
    print(f"  Tenants: {contract.initiating_tenant} -> {contract.executing_tenant}")
    print(f"  Task type: {contract.task_type}")
    return 0


def run_federation_contract_list(tenant_id: str | None = None) -> int:
    """List federated task contracts."""
    contracts = _get_negotiator().list_contracts(tenant_id=tenant_id)
    if not contracts:
        print("No federated contracts registered.")
        return 0
    for c in contracts:
        print(
            f"{c.contract_id}  {c.status:<10}  {c.initiating_tenant} -> {c.executing_tenant}  ({c.task_type})"
        )
    return 0


def run_mesh_peers_register(
    *,
    node_id: str,
    tenant_id: str,
    endpoint: str,
    capabilities_csv: str = "",
) -> int:
    """Register a peer worker node in the local self-healing mesh."""
    caps = [c.strip() for c in capabilities_csv.split(",") if c.strip()]
    node = MeshNodeInfo(
        node_id=node_id,
        tenant_id=tenant_id,
        endpoint=endpoint,
        capabilities=caps,
    )
    try:
        registered = _get_mesh().register_node(node)
    except MeshError as exc:
        sys.stderr.write(f"Error registering mesh peer: {exc}\n")
        return 1
    print(
        f"Mesh peer registered: {registered.node_id} [{registered.status}] ({registered.endpoint})"
    )
    return 0


def run_mesh_peers_list() -> int:
    """List registered peers in the self-healing mesh."""
    nodes = _get_mesh().list_nodes()
    if not nodes:
        print("No mesh peers registered.")
        return 0
    for n in nodes:
        caps = ",".join(n.capabilities) if n.capabilities else "none"
        print(
            f"{n.node_id}  {n.status:<8}  tenant={n.tenant_id}  tasks={n.active_tasks}/{n.max_concurrency}  caps={caps}"
        )
    return 0


def run_mesh_peers_probe() -> int:
    """Run a gossip health probe across registered mesh peers."""
    report: dict[str, Any] = _get_mesh().run_gossip_probe()
    print(
        f"Mesh probe complete: retired={len(report['retired'])} "
        f"migrated={len(report['migrated'])} orphaned={len(report['orphaned'])}"
    )
    return 0
