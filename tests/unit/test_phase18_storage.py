"""Unit tests for Phase 18 durable SQLite WAL storage (contracts, mesh, lineage)."""

from __future__ import annotations

from pathlib import Path

import pytest
from atlas_federation.contract import ContractNegotiator, FederationContractStatus
from atlas_federation.lineage import BlindedMerkleLineage
from atlas_federation.storage import FederationMeshStorage


def test_contracts_persist_across_restart(tmp_path: Path) -> None:
    db_file = tmp_path / "fed_phase18.db"
    store1 = FederationMeshStorage(db_file)
    negotiator = ContractNegotiator()
    contract = negotiator.propose(
        initiating_tenant="tenant_a",
        executing_tenant="tenant_b",
        task_type="settlement_check",
        input_schema={"tx_id": "str"},
        output_schema={"ok": "bool"},
        initiator_secret="mock-secret-a",
        now=100.0,
    )
    store1.save_contract(contract)

    # Reopen from disk to prove durability across process restarts.
    store2 = FederationMeshStorage(db_file)
    loaded = store2.get_contract(contract.contract_id)
    assert loaded is not None
    assert loaded.status == FederationContractStatus.PROPOSED
    assert loaded.initiator_signature == contract.initiator_signature
    assert len(store2.list_contracts(tenant_id="tenant_a")) == 1
    assert len(store2.list_contracts(tenant_id="tenant_other")) == 0


def test_mesh_peers_and_monotonic_fencing_leases(tmp_path: Path) -> None:
    db_file = tmp_path / "mesh_phase18.db"
    store = FederationMeshStorage(db_file)
    store.save_mesh_peer(
        node_id="node_1",
        tenant_id="tenant_a",
        endpoint="https://node1.example",
        capabilities=["gpu"],
        status="HEALTHY",
        last_heartbeat=200.0,
    )
    store.save_mesh_peer(
        node_id="node_2",
        tenant_id="tenant_a",
        endpoint="https://node2.example",
        capabilities=["gpu"],
        status="HEALTHY",
        last_heartbeat=200.0,
    )
    store.save_mesh_lease(
        task_id="task_m1",
        node_id="node_1",
        fencing_token=1,
        required_capabilities=["gpu"],
        assigned_at=201.0,
    )
    # Stale fencing token must be rejected.
    with pytest.raises(ValueError, match="Stale fencing token"):
        store.save_mesh_lease(
            task_id="task_m1",
            node_id="node_2",
            fencing_token=1,
            required_capabilities=["gpu"],
            assigned_at=202.0,
        )
    # Higher fencing token migrates the lease cleanly.
    store.save_mesh_lease(
        task_id="task_m1",
        node_id="node_2",
        fencing_token=2,
        required_capabilities=["gpu"],
        assigned_at=203.0,
    )
    lease = store.get_mesh_lease("task_m1")
    assert lease is not None
    assert lease["node_id"] == "node_2"
    assert lease["fencing_token"] == 2
    assert len(store.list_mesh_peers()) == 2


def test_blinded_lineage_nodes_persist_without_private_payload() -> None:
    store = FederationMeshStorage(":memory:")
    lineage = BlindedMerkleLineage(organization_id="org_prod")
    node = lineage.record_decision(
        tenant_id="tenant_a",
        blinded_label="step_1",
        internal_payload={"private_margin": 0.91},
    )
    store.save_blinded_lineage_node("org_prod", node)
    nodes = store.list_blinded_lineage_nodes("org_prod")
    assert len(nodes) == 1
    assert nodes[0].salted_commitment == node.salted_commitment
    assert "private_margin" not in nodes[0].model_dump_json()
    store.close()


def test_sqlite_indexes_match_migration_021(tmp_path: Path) -> None:
    import sqlite3

    db_file = tmp_path / "indexes_phase18.db"
    store = FederationMeshStorage(db_file)
    # Verify initialize() is idempotent across repeated calls.
    store.initialize()

    expected_indexes = {
        "idx_fed_contracts_tenants",
        "idx_fed_contracts_status",
        "idx_mesh_peers_tenant_status",
        "idx_mesh_leases_node",
        "idx_blinded_lineage_org_tenant",
    }
    conn = sqlite3.connect(db_file)
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'index';").fetchall()
        actual_indexes = {row[0] for row in rows}
    finally:
        conn.close()

    assert expected_indexes.issubset(actual_indexes)


def test_fencing_counter_persists_after_full_lease_drain_and_restart(tmp_path: Path) -> None:
    db_file = tmp_path / "fencing_drain.db"
    store1 = FederationMeshStorage(db_file)
    store1.save_mesh_peer(
        node_id="node_a",
        tenant_id="tenant_a",
        endpoint="https://node-a.example",
        capabilities=["cpu"],
        status="HEALTHY",
        last_heartbeat=100.0,
    )
    store1.save_mesh_lease(
        task_id="task_1",
        node_id="node_a",
        fencing_token=1,
        required_capabilities=["cpu"],
        assigned_at=101.0,
    )
    store1.save_mesh_lease(
        task_id="task_2",
        node_id="node_a",
        fencing_token=4,
        required_capabilities=["cpu"],
        assigned_at=102.0,
    )
    assert store1.get_fencing_counter() == 4

    # Drain every active lease.
    assert store1.delete_mesh_lease("task_1") is True
    assert store1.commit_mesh_lease("task_2", "node_a", active_tasks=0) is True
    assert store1.delete_mesh_lease("task_missing") is False
    assert store1.list_mesh_leases() == []

    # Reopen from disk: fencing counter must remain 4, never reset to 0.
    store2 = FederationMeshStorage(db_file)
    assert store2.list_mesh_leases() == []
    assert store2.get_fencing_counter() == 4
    assert store2.get_metadata("fencing_counter") == "4"

    # Monotonic setter & advance helpers never lower the counter.
    assert store2.set_fencing_counter(2) == 4
    assert store2.set_fencing_counter(7) == 7
    assert store2.advance_fencing_counter() == 8
    assert store2.advance_fencing_counter(5) == 8
    assert store2.advance_fencing_counter(12) == 12

    with pytest.raises(ValueError, match="negative"):
        store2.set_fencing_counter(-1)
    with pytest.raises(ValueError, match="negative"):
        store2.advance_fencing_counter(-3)

    # Reopen again and confirm persisted high-water mark.
    store3 = FederationMeshStorage(db_file)
    assert store3.get_fencing_counter() == 12

    # Corrupted metadata fails closed with ValueError instead of swallowing.
    store3.set_metadata("fencing_counter", "corrupted")
    with pytest.raises(ValueError, match="Invalid persisted"):
        store3.get_fencing_counter()


def test_commit_mesh_lease_preserves_pre_metadata_lease_and_atomic_update_rolls_back(
    tmp_path: Path,
) -> None:
    import sqlite3

    db_file = tmp_path / "atomic_mesh.db"
    store = FederationMeshStorage(db_file)
    store.save_mesh_peer(
        node_id="node_1",
        tenant_id="t1",
        endpoint="https://n1.example",
        capabilities=["gpu"],
        status="HEALTHY",
        last_heartbeat=100.0,
        active_tasks=1,
    )
    # Simulate an upgraded DB containing an active lease with no mesh_metadata row.
    conn = sqlite3.connect(db_file)
    try:
        conn.execute(
            """
            INSERT INTO mesh_task_leases (task_id, node_id, fencing_token, required_capabilities, assigned_at)
            VALUES (?, ?, ?, ?, ?);
            """,
            ("legacy_task", "node_1", 9, '["gpu"]', 101.0),
        )
        conn.commit()
    finally:
        conn.close()

    assert store.commit_mesh_lease("legacy_task", "node_1", active_tasks=0) is True
    assert store.list_mesh_leases() == []
    assert store.get_fencing_counter() == 9
    peers = store.list_mesh_peers()
    assert peers[0]["active_tasks"] == 0

    # Seed a valid lease at token 5; atomic_update failing on stale token 4 must roll back peer edit.
    store.save_mesh_lease(
        task_id="task_guard",
        node_id="node_1",
        fencing_token=5,
        required_capabilities=["gpu"],
        assigned_at=102.0,
    )
    with pytest.raises(ValueError, match="Stale fencing token"):
        store.atomic_update(
            peers=[
                {
                    "node_id": "node_1",
                    "tenant_id": "t1",
                    "endpoint": "https://n1.example",
                    "capabilities": ["gpu"],
                    "status": "DEAD",
                    "last_heartbeat": 103.0,
                    "missed_heartbeats": 3,
                    "active_tasks": 99,
                    "max_concurrency": 10,
                }
            ],
            leases=[
                {
                    "task_id": "task_guard",
                    "node_id": "node_1",
                    "fencing_token": 4,
                    "required_capabilities": ["gpu"],
                    "assigned_at": 104.0,
                }
            ],
        )

    peers_after = store.list_mesh_peers()
    assert peers_after[0]["status"] == "HEALTHY"
    assert peers_after[0]["active_tasks"] == 0
    assert store.get_fencing_counter() == 9
