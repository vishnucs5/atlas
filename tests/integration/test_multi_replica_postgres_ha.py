"""Multi-replica PostgreSQL HA integration tests for auth, federation, and enterprise APIs."""

from __future__ import annotations

import pathlib
import tempfile
import time

import psycopg
import pytest
from atlas_api.auth import (
    _hash_token,
    close_token_registry,
    configure_token_registry,
    reset_token_registry,
    revoke_token,
    set_token_expiry,
)
from atlas_api.main import create_app
from atlas_federation.contract import ContractNegotiator
from atlas_federation.storage import FederationMeshStorage
from fastapi.testclient import TestClient


@pytest.fixture()
def pg_uri():
    """Start an isolated embedded PostgreSQL server for multi-replica HA verification."""
    try:
        from embedded_postgres import PostgresServer

        temp_dir = pathlib.Path(tempfile.mkdtemp(prefix="atlas_ha_pg_"))
        server = PostgresServer(temp_dir)
        server.ensure_pgdata_inited()
        server.ensure_postgres_running()
        uri = server.get_uri()
    except Exception as exc:
        pytest.skip(f"Embedded postgres not available in test environment: {exc}")

    try:
        yield uri
    finally:
        close_token_registry()
        server.cleanup()


def test_shared_postgres_token_revocation_and_expiry_across_replicas(
    pg_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Revoking or expiring a token on Replica A immediately blocks it on Replica B."""
    monkeypatch.setenv("ATLAS_DATABASE_URL", pg_uri)
    monkeypatch.setenv("ATLAS_CORS_ORIGINS", "https://atlas.example.com")

    try:
        with TestClient(create_app()) as replica_a:
            assert (
                replica_a.get(
                    "/api/v1/tasks", headers={"Authorization": "Bearer operator-key"}
                ).status_code
                == 200
            )
            revoke_token("operator-key")
            set_token_expiry("viewer-key", time.time() - 10.0)

        # Confirm raw tokens are never stored in PostgreSQL; only SHA-256 hashes.
        with psycopg.connect(pg_uri) as conn:
            rows = conn.execute("SELECT token_hash, revoked FROM api_token_registry;").fetchall()
        stored_hashes = {r[0] for r in rows}
        assert _hash_token("operator-key") in stored_hashes
        assert "operator-key" not in stored_hashes
        assert "viewer-key" not in stored_hashes

        # Simulate a second API replica with a brand-new connection pool.
        close_token_registry()
        configure_token_registry(pg_uri)

        with TestClient(create_app()) as replica_b:
            res_revoked = replica_b.get(
                "/api/v1/tasks", headers={"Authorization": "Bearer operator-key"}
            )
            assert res_revoked.status_code == 401
            assert "revoked" in res_revoked.json()["detail"].lower()

            res_expired = replica_b.get(
                "/api/v1/tasks", headers={"Authorization": "Bearer viewer-key"}
            )
            assert res_expired.status_code == 401
            assert "expired" in res_expired.json()["detail"].lower()
    finally:
        reset_token_registry()


def test_federation_storage_and_routes_sync_across_replicas_on_postgres(
    pg_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FederationMeshStorage and federation routes share contracts, leases, and lineage across replicas."""
    store = FederationMeshStorage(postgres_url=pg_uri)
    try:
        negotiator = ContractNegotiator()
        contract = negotiator.propose(
            initiating_tenant="org_1",
            executing_tenant="org_2",
            task_type="verify",
            input_schema={},
            output_schema={},
            initiator_secret="secret-a",
            now=100.0,
        )
        store.save_contract(contract)
        assert store.get_contract(contract.contract_id) is not None

        store.save_mesh_peer(
            node_id="peer_direct",
            tenant_id="org_1",
            endpoint="https://peer-direct.example",
            capabilities=["cpu"],
            status="HEALTHY",
            last_heartbeat=100.0,
        )
        store.save_mesh_lease(
            task_id="task_direct",
            node_id="peer_direct",
            fencing_token=1,
            required_capabilities=["cpu"],
            assigned_at=101.0,
        )
        with pytest.raises(ValueError, match="Stale fencing token"):
            store.save_mesh_lease(
                task_id="task_direct",
                node_id="peer_direct",
                fencing_token=1,
                required_capabilities=["cpu"],
                assigned_at=102.0,
            )
        assert store.delete_mesh_lease("task_direct") is True
        assert store.get_fencing_counter() == 1
    finally:
        store.close()

    monkeypatch.setenv("ATLAS_DATABASE_URL", pg_uri)
    monkeypatch.setenv("ATLAS_CORS_ORIGINS", "https://atlas.example.com")
    monkeypatch.delenv("ATLAS_FEDERATION_DB_PATH", raising=False)

    with TestClient(create_app()) as replica_a, TestClient(create_app()) as replica_b:
        prop = replica_a.post(
            "/api/v1/federation/contracts",
            headers={"X-Initiator-Secret": "init-secret-ha"},
            json={
                "initiating_tenant": "org_alpha",
                "executing_tenant": "org_beta",
                "task_type": "ha_sync",
            },
        )
        assert prop.status_code == 200
        cid = prop.json()["contract_id"]

        # Replica B immediately sees the contract created on Replica A.
        fetched = replica_b.get(f"/api/v1/federation/contracts/{cid}")
        assert fetched.status_code == 200
        assert fetched.json()["task_type"] == "ha_sync"

        # Register peer & assign lease on Replica A; commit on Replica B.
        reg = replica_a.post(
            "/api/v1/mesh/peers",
            json={
                "node_id": "ha_node_1",
                "tenant_id": "org_alpha",
                "endpoint": "https://ha-node-1.example",
                "capabilities": ["gpu"],
                "max_concurrency": 4,
            },
        )
        assert reg.status_code == 200

        assign = replica_a.post(
            "/api/v1/mesh/tasks",
            json={"task_id": "ha_task_1", "required_capabilities": ["gpu"]},
        )
        assert assign.status_code == 200
        token = assign.json()["fencing_token"]

        commit = replica_b.post(
            "/api/v1/mesh/tasks/ha_task_1/commit",
            json={"node_id": "ha_node_1", "fencing_token": token},
        )
        assert commit.status_code == 200
        assert commit.json()["committed"] is True


def test_enterprise_routes_and_session_revocation_across_replicas_on_postgres(
    pg_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enterprise orgs, sessions, revocations, and audit chains sync across API replicas via Postgres."""
    monkeypatch.setenv("ATLAS_DATABASE_URL", pg_uri)
    monkeypatch.setenv("ATLAS_CORS_ORIGINS", "https://atlas.example.com")
    monkeypatch.delenv("ATLAS_ENTERPRISE_DB_PATH", raising=False)

    with TestClient(create_app()) as replica_a, TestClient(create_app()) as replica_b:
        created = replica_a.post(
            "/api/v1/enterprise/organizations",
            json={
                "name": "HA Corp",
                "slug": "ha-corp",
                "owner_email": "owner@hacorp.example",
                "owner_name": "HA Owner",
            },
        )
        assert created.status_code == 200
        body = created.json()
        org_id = body["organization"]["org_id"]
        owner_id = body["owner"]["user_id"]
        session_token = body["session_token"]

        # Replica B accepts the session minted by Replica A.
        res_b = replica_b.get(
            f"/api/v1/enterprise/organizations/{org_id}",
            headers={"Authorization": f"Bearer {session_token}"},
        )
        assert res_b.status_code == 200
        assert res_b.json()["slug"] == "ha-corp"

        # Login on Replica B creates a second audit entry chained onto Replica A's sequence=1.
        login_b = replica_b.post(
            "/api/v1/enterprise/iam/login",
            json={"user_id": owner_id, "org_id": org_id},
        )
        assert login_b.status_code == 200
        second_token = login_b.json()["token_id"]

        # Verify cryptographic audit chain integrity across both replicas' entries.
        verify_a = replica_a.get(
            "/api/v1/enterprise/audit/verify",
            params={"org_id": org_id},
            headers={"Authorization": f"Bearer {second_token}"},
        )
        assert verify_a.status_code == 200
        assert verify_a.json()["is_intact"] is True

        audit_list_a = replica_a.get(
            "/api/v1/enterprise/audit",
            params={"caller_user_id": owner_id, "org_id": org_id},
            headers={"Authorization": f"Bearer {second_token}"},
        )
        assert audit_list_a.status_code == 200
        assert len(audit_list_a.json()) >= 2

        # Revoke first session on Replica A -> Replica B immediately rejects it.
        rev = replica_a.post(
            f"/api/v1/enterprise/iam/sessions/{session_token}/revoke",
            headers={"Authorization": f"Bearer {second_token}"},
        )
        assert rev.status_code == 200

        rejected_b = replica_b.get(
            f"/api/v1/enterprise/organizations/{org_id}",
            headers={"Authorization": f"Bearer {session_token}"},
        )
        assert rejected_b.status_code == 401
