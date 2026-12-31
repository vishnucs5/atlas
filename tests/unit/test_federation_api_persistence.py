"""Restart-persistence unit tests for Phase 18 Federation & Mesh API routes."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from atlas_api.main import create_app
from atlas_api.routes import federation as federation_route
from atlas_federation.lineage import BlindedLineageBundle, BlindedMerkleLineage
from atlas_mesh.discovery import MeshNodeStatus
from fastapi.testclient import TestClient

INITIATOR_SECRET = "test-initiator-signing-secret-01"
EXECUTOR_SECRET = "test-executor-signing-secret-02"
LINEAGE_SECRET = "test-lineage-signing-secret-03"


def _dump_db_text(db_path: Path) -> str:
    """Return a JSON dump of every row in every table of the SQLite database."""
    conn = sqlite3.connect(str(db_path))
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name;"
            ).fetchall()
        ]
        dump: dict[str, list[tuple[object, ...]]] = {}
        for table in tables:
            dump[table] = conn.execute(f"SELECT * FROM {table};").fetchall()
        return json.dumps(dump, default=str)
    finally:
        conn.close()


def test_contract_lifecycle_persists_across_app_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "federation_contracts.db"
    monkeypatch.setenv("ATLAS_FEDERATION_DB_PATH", str(db_path))

    client1 = TestClient(create_app())
    res_prop = client1.post(
        "/api/v1/federation/contracts",
        headers={"X-Initiator-Secret": INITIATOR_SECRET},
        json={
            "initiating_tenant": "org_alpha",
            "executing_tenant": "org_beta",
            "task_type": "compliance_attestation",
            "input_schema": {"bundle_hash": "str"},
            "output_schema": {"approved": "bool"},
            "max_duration_seconds": 90.0,
            "sla_timeout_penalty_usd": 50.0,
        },
    )
    assert res_prop.status_code == 200
    proposed = res_prop.json()
    cid = proposed["contract_id"]
    assert proposed["status"] == "PROPOSED"

    res_cs = client1.post(
        f"/api/v1/federation/contracts/{cid}/countersign",
        headers={
            "X-Initiator-Secret": INITIATOR_SECRET,
            "X-Executor-Secret": EXECUTOR_SECRET,
        },
    )
    assert res_cs.status_code == 200
    signed = res_cs.json()
    assert signed["status"] == "SIGNED"

    # Simulate process/router restart with a fresh FastAPI app against the same DB file.
    client2 = TestClient(create_app())
    res_get = client2.get(f"/api/v1/federation/contracts/{cid}")
    assert res_get.status_code == 200
    assert res_get.json()["status"] == "SIGNED"
    assert res_get.json()["initiator_signature"] == signed["initiator_signature"]
    assert res_get.json()["executor_signature"] == signed["executor_signature"]

    res_list = client2.get("/api/v1/federation/contracts", params={"tenant_id": "org_beta"})
    assert res_list.status_code == 200
    assert [c["contract_id"] for c in res_list.json()] == [cid]

    res_other = client2.get("/api/v1/federation/contracts", params={"tenant_id": "org_gamma"})
    assert res_other.status_code == 200
    assert res_other.json() == []

    res_act = client2.post(
        f"/api/v1/federation/contracts/{cid}/activate",
        headers={
            "X-Initiator-Secret": INITIATOR_SECRET,
            "X-Executor-Secret": EXECUTOR_SECRET,
        },
    )
    assert res_act.status_code == 200
    assert res_act.json()["status"] == "ACTIVE"

    # Third app instance confirms ACTIVE state survived restart.
    client3 = TestClient(create_app())
    res_final = client3.get(f"/api/v1/federation/contracts/{cid}")
    assert res_final.status_code == 200
    assert res_final.json()["status"] == "ACTIVE"

    # Signing secrets must never be persisted anywhere in the SQLite file.
    db_dump = _dump_db_text(db_path)
    assert INITIATOR_SECRET not in db_dump
    assert EXECUTOR_SECRET not in db_dump
    raw_bytes = db_path.read_bytes()
    assert INITIATOR_SECRET.encode() not in raw_bytes
    assert EXECUTOR_SECRET.encode() not in raw_bytes


def test_mesh_peers_and_fenced_leases_persist_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "federation_mesh.db"
    monkeypatch.setenv("ATLAS_FEDERATION_DB_PATH", str(db_path))

    client1 = TestClient(create_app())
    for node_id in ("node_a", "node_b"):
        res = client1.post(
            "/api/v1/mesh/peers",
            json={
                "node_id": node_id,
                "tenant_id": "tenant_mesh",
                "endpoint": f"https://{node_id}.example",
                "capabilities": ["gpu"],
                "max_concurrency": 4,
            },
        )
        assert res.status_code == 200

    res_task1 = client1.post(
        "/api/v1/mesh/tasks",
        json={"task_id": "task_persist_1", "required_capabilities": ["gpu"]},
    )
    assert res_task1.status_code == 200
    lease1 = res_task1.json()
    token1 = lease1["fencing_token"]
    owner1 = lease1["node_id"]

    # Restart #1: verify peer load, heartbeat, stale token rejection, monotonic new token, commit.
    client2 = TestClient(create_app())
    peers = {p["node_id"]: p for p in client2.get("/api/v1/mesh/peers").json()}
    assert set(peers) == {"node_a", "node_b"}
    assert peers[owner1]["active_tasks"] == 1

    res_hb = client2.post(f"/api/v1/mesh/peers/{owner1}/heartbeat")
    assert res_hb.status_code == 200
    assert res_hb.json()["status"] == MeshNodeStatus.HEALTHY

    res_stale = client2.post(
        "/api/v1/mesh/tasks/task_persist_1/commit",
        json={"node_id": owner1, "fencing_token": token1 + 10},
    )
    assert res_stale.status_code == 409

    res_task2 = client2.post(
        "/api/v1/mesh/tasks",
        json={"task_id": "task_persist_2", "required_capabilities": ["gpu"]},
    )
    assert res_task2.status_code == 200
    lease2 = res_task2.json()
    assert lease2["fencing_token"] > token1

    res_commit1 = client2.post(
        "/api/v1/mesh/tasks/task_persist_1/commit",
        json={"node_id": owner1, "fencing_token": token1},
    )
    assert res_commit1.status_code == 200
    assert res_commit1.json()["committed"] is True

    # Restart #2: committed task must stay gone; uncommitted task must remain fenced.
    client3 = TestClient(create_app())
    res_recommit = client3.post(
        "/api/v1/mesh/tasks/task_persist_1/commit",
        json={"node_id": owner1, "fencing_token": token1},
    )
    assert res_recommit.status_code == 404

    res_stale2 = client3.post(
        "/api/v1/mesh/tasks/task_persist_2/commit",
        json={"node_id": lease2["node_id"], "fencing_token": lease2["fencing_token"] - 1 or 999},
    )
    assert res_stale2.status_code == 409

    res_commit2 = client3.post(
        "/api/v1/mesh/tasks/task_persist_2/commit",
        json={"node_id": lease2["node_id"], "fencing_token": lease2["fencing_token"]},
    )
    assert res_commit2.status_code == 200

    peers_after = {p["node_id"]: p for p in client3.get("/api/v1/mesh/peers").json()}
    assert peers_after["node_a"]["active_tasks"] == 0
    assert peers_after["node_b"]["active_tasks"] == 0


def test_gossip_probe_migration_persists_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "federation_probe.db"
    monkeypatch.setenv("ATLAS_FEDERATION_DB_PATH", str(db_path))

    client1 = TestClient(create_app())
    for node_id in ("node_dead", "node_alive"):
        res = client1.post(
            "/api/v1/mesh/peers",
            json={
                "node_id": node_id,
                "tenant_id": "tenant_probe",
                "endpoint": f"https://{node_id}.example",
                "capabilities": ["inference"],
            },
        )
        assert res.status_code == 200

    res_task = client1.post(
        "/api/v1/mesh/tasks",
        json={"task_id": "task_mig_persist", "required_capabilities": ["inference"]},
    )
    assert res_task.status_code == 200
    lease = res_task.json()
    dead_node = lease["node_id"]
    alive_node = "node_dead" if dead_node == "node_alive" else "node_alive"
    old_token = lease["fencing_token"]

    # Backdate dead_node heartbeat in SQLite to simulate missed heartbeats across restarts.
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE mesh_peers SET last_heartbeat = 1.0 WHERE node_id = ?;",
            (dead_node,),
        )
        conn.commit()
    finally:
        conn.close()

    client2 = TestClient(create_app())
    report: dict[str, object] = {}
    for _ in range(3):
        assert client2.post(f"/api/v1/mesh/peers/{alive_node}/heartbeat").status_code == 200
        res_probe = client2.post("/api/v1/mesh/probe")
        assert res_probe.status_code == 200
        report = res_probe.json()

    assert dead_node in report["retired"]  # type: ignore[operator]
    migrated = report["migrated"]  # type: ignore[assignment]
    assert len(migrated) == 1  # type: ignore[arg-type]
    new_token = migrated[0]["new_fencing_token"]  # type: ignore[index]
    assert new_token > old_token

    # Restart after migration and verify both DEAD peer status and new fencing token persisted.
    client3 = TestClient(create_app())
    dead_peers = client3.get("/api/v1/mesh/peers", params={"status_filter": "DEAD"}).json()
    assert [p["node_id"] for p in dead_peers] == [dead_node]

    res_stale = client3.post(
        "/api/v1/mesh/tasks/task_mig_persist/commit",
        json={"node_id": dead_node, "fencing_token": old_token},
    )
    assert res_stale.status_code == 409

    res_commit = client3.post(
        "/api/v1/mesh/tasks/task_mig_persist/commit",
        json={"node_id": alive_node, "fencing_token": new_token},
    )
    assert res_commit.status_code == 200


def test_blinded_lineage_persists_without_private_payload_or_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "federation_lineage.db"
    monkeypatch.setenv("ATLAS_FEDERATION_DB_PATH", str(db_path))

    secret_marker_1 = "PRIVATE_REASONING_ALPHA_9821"
    secret_marker_2 = "PROPRIETARY_SCORE_BETA_4410"

    client1 = TestClient(create_app())
    res1 = client1.post(
        "/api/v1/federation/lineage/decisions",
        json={
            "tenant_id": "org_alpha",
            "blinded_label": "decision_1",
            "internal_payload": {"note": secret_marker_1, "margin": 0.87},
        },
    )
    res2 = client1.post(
        "/api/v1/federation/lineage/decisions",
        json={
            "tenant_id": "org_alpha",
            "blinded_label": "decision_2",
            "internal_payload": {"note": secret_marker_2, "score": 99.4},
        },
    )
    assert res1.status_code == 200
    assert res2.status_code == 200

    export1 = client1.post(
        "/api/v1/federation/lineage/export",
        headers={"X-Lineage-Secret": LINEAGE_SECRET},
    )
    assert export1.status_code == 200
    bundle1 = export1.json()
    assert bundle1["node_count"] == 2

    # Restart and export again — Merkle root and blinded commitments must match exactly.
    client2 = TestClient(create_app())
    export2 = client2.post(
        "/api/v1/federation/lineage/export",
        headers={"X-Lineage-Secret": LINEAGE_SECRET},
    )
    assert export2.status_code == 200
    bundle2 = export2.json()
    assert bundle2["root_hash"] == bundle1["root_hash"]
    assert bundle2["node_count"] == 2
    assert bundle2["nodes"] == bundle1["nodes"]
    assert (
        BlindedMerkleLineage.verify_bundle_signature(
            BlindedLineageBundle.model_validate(bundle2),
            signing_secret=LINEAGE_SECRET,
        )
        is True
    )

    # Confirm zero raw private payloads and zero signing secrets exist in SQLite or bundle.
    db_dump = _dump_db_text(db_path)
    bundle_text = json.dumps(bundle2)
    raw_bytes = db_path.read_bytes()
    for forbidden in (secret_marker_1, secret_marker_2, LINEAGE_SECRET):
        assert forbidden not in db_dump
        assert forbidden not in bundle_text
        assert forbidden.encode() not in raw_bytes


def test_memory_default_and_empty_env_var_isolate_app_instances(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ATLAS_FEDERATION_DB_PATH", raising=False)

    client1 = TestClient(create_app())
    res_prop = client1.post(
        "/api/v1/federation/contracts",
        headers={"X-Initiator-Secret": INITIATOR_SECRET},
        json={
            "initiating_tenant": "t1",
            "executing_tenant": "t2",
            "task_type": "ephemeral_task",
        },
    )
    assert res_prop.status_code == 200

    monkeypatch.setenv("ATLAS_FEDERATION_DB_PATH", "")
    client2 = TestClient(create_app())
    assert client2.get("/api/v1/federation/contracts").json() == []


def test_storage_write_failure_rolls_back_and_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "federation_rollback.db"
    monkeypatch.setenv("ATLAS_FEDERATION_DB_PATH", str(db_path))

    app = create_app()
    client = TestClient(app, raise_server_exceptions=False)

    # Trigger lazy initialization of app.state.federation_state.
    assert client.get("/api/v1/federation/contracts").status_code == 200
    fed_state = app.state.federation_state

    def _fail_save_contract(_contract: object) -> None:
        raise sqlite3.OperationalError("simulated disk full")

    monkeypatch.setattr(fed_state.storage, "save_contract", _fail_save_contract)
    res_fail = client.post(
        "/api/v1/federation/contracts",
        headers={"X-Initiator-Secret": INITIATOR_SECRET},
        json={
            "initiating_tenant": "t1",
            "executing_tenant": "t2",
            "task_type": "fail_write",
        },
    )
    assert res_fail.status_code == 500
    assert client.get("/api/v1/federation/contracts").json() == []

    # Verify stale fencing token rejection during lease persistence rolls back and returns 409.
    assert (
        client.post(
            "/api/v1/mesh/peers",
            json={
                "node_id": "node_rb",
                "tenant_id": "t1",
                "endpoint": "https://node-rb.example",
                "capabilities": ["cpu"],
            },
        ).status_code
        == 200
    )

    def _fail_stale_lease(**_kwargs: object) -> None:
        raise ValueError("Stale fencing token 1 <= 5 for 'task_rb'.")

    monkeypatch.setattr(fed_state.storage, "save_mesh_lease", _fail_stale_lease)
    res_conflict = client.post(
        "/api/v1/mesh/tasks",
        json={"task_id": "task_rb", "required_capabilities": ["cpu"]},
    )
    assert res_conflict.status_code == 409
    assert fed_state.mesh_registry.get_lease("task_rb") is None
    assert fed_state.mesh_registry._nodes["node_rb"].active_tasks == 0


def test_fencing_counter_never_resets_after_full_lease_drain_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "federation_drain.db"
    monkeypatch.setenv("ATLAS_FEDERATION_DB_PATH", str(db_path))

    client1 = TestClient(create_app())
    assert (
        client1.post(
            "/api/v1/mesh/peers",
            json={
                "node_id": "node_drain",
                "tenant_id": "tenant_drain",
                "endpoint": "https://node-drain.example",
                "capabilities": ["cpu"],
                "max_concurrency": 10,
            },
        ).status_code
        == 200
    )
    t1 = client1.post(
        "/api/v1/mesh/tasks",
        json={"task_id": "drain_1", "required_capabilities": ["cpu"]},
    ).json()
    t2 = client1.post(
        "/api/v1/mesh/tasks",
        json={"task_id": "drain_2", "required_capabilities": ["cpu"]},
    ).json()
    assert t2["fencing_token"] > t1["fencing_token"]

    # Commit ALL leases so mesh_task_leases is completely empty.
    for lease in (t1, t2):
        res = client1.post(
            f"/api/v1/mesh/tasks/{lease['task_id']}/commit",
            json={"node_id": lease["node_id"], "fencing_token": lease["fencing_token"]},
        )
        assert res.status_code == 200

    # Restart app with zero active leases; counter must hydrate from mesh_metadata.
    app2 = create_app()
    client2 = TestClient(app2)
    t3 = client2.post(
        "/api/v1/mesh/tasks",
        json={"task_id": "drain_3", "required_capabilities": ["cpu"]},
    ).json()
    assert t3["fencing_token"] == t2["fencing_token"] + 1
    assert app2.state.federation_state.storage.get_fencing_counter() == t3["fencing_token"]

    # Commit t3, advance stored counter directly above active leases, restart again.
    assert (
        client2.post(
            "/api/v1/mesh/tasks/drain_3/commit",
            json={"node_id": t3["node_id"], "fencing_token": t3["fencing_token"]},
        ).status_code
        == 200
    )
    app2.state.federation_state.storage.set_fencing_counter(42)

    client3 = TestClient(create_app())
    t4 = client3.post(
        "/api/v1/mesh/tasks",
        json={"task_id": "drain_4", "required_capabilities": ["cpu"]},
    ).json()
    assert t4["fencing_token"] == 43


def test_federation_route_avoids_private_storage_attributes() -> None:
    route_source = Path(federation_route.__file__).read_text(encoding="utf-8")
    for forbidden in ("._lock", "._get_connection", "._conn"):
        assert forbidden not in route_source


def test_concurrent_lazy_state_init_runs_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "federation_init_race.db"
    monkeypatch.setenv("ATLAS_FEDERATION_DB_PATH", str(db_path))

    real_loader = federation_route._load_federation_state
    call_count = 0
    count_lock = threading.Lock()

    def _slow_loader(*args: object, **kwargs: object) -> object:
        nonlocal call_count
        time.sleep(0.05)
        with count_lock:
            call_count += 1
        return real_loader(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(federation_route, "_load_federation_state", _slow_loader)

    app = create_app()
    workers = 8
    barrier = threading.Barrier(workers)

    def _fetch(_idx: int) -> int:
        with TestClient(app) as client:
            barrier.wait()
            res = client.get("/api/v1/federation/contracts")
            assert res.status_code == 200
            return id(app.state.federation_state)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        state_ids = list(pool.map(_fetch, range(workers)))

    assert call_count == 1
    assert len(set(state_ids)) == 1


def test_concurrent_mesh_assign_and_commit_thread_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "federation_concurrent.db"
    monkeypatch.setenv("ATLAS_FEDERATION_DB_PATH", str(db_path))

    app = create_app()
    client = TestClient(app)
    for node_id in ("node_c1", "node_c2"):
        assert (
            client.post(
                "/api/v1/mesh/peers",
                json={
                    "node_id": node_id,
                    "tenant_id": "tenant_conc",
                    "endpoint": f"https://{node_id}.example",
                    "capabilities": ["cpu"],
                    "max_concurrency": 32,
                },
            ).status_code
            == 200
        )

    total_tasks = 24
    barrier = threading.Barrier(8)

    def _assign(idx: int) -> dict[str, object]:
        if idx < 8:
            barrier.wait()
        res = client.post(
            "/api/v1/mesh/tasks",
            json={"task_id": f"conc_task_{idx}", "required_capabilities": ["cpu"]},
        )
        assert res.status_code == 200
        return res.json()

    with ThreadPoolExecutor(max_workers=8) as pool:
        leases = list(pool.map(_assign, range(total_tasks)))

    tokens = sorted(int(lease["fencing_token"]) for lease in leases)  # type: ignore[arg-type]
    assert tokens == list(range(1, total_tasks + 1))

    peers = client.get("/api/v1/mesh/peers").json()
    assert sum(p["active_tasks"] for p in peers) == total_tasks
    assert app.state.federation_state.storage.get_fencing_counter() == total_tasks

    def _commit(lease: dict[str, object]) -> None:
        res = client.post(
            f"/api/v1/mesh/tasks/{lease['task_id']}/commit",
            json={"node_id": lease["node_id"], "fencing_token": lease["fencing_token"]},
        )
        assert res.status_code == 200

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_commit, leases))

    peers_after = client.get("/api/v1/mesh/peers").json()
    assert sum(p["active_tasks"] for p in peers_after) == 0
    assert app.state.federation_state.storage.list_mesh_leases() == []

    # Restart after full concurrent drain: next fencing token must be total_tasks + 1.
    client_restart = TestClient(create_app())
    next_lease = client_restart.post(
        "/api/v1/mesh/tasks",
        json={"task_id": "conc_after_restart", "required_capabilities": ["cpu"]},
    ).json()
    assert next_lease["fencing_token"] == total_tasks + 1


def test_probe_atomic_update_failure_rolls_back_in_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "federation_probe_rb.db"
    monkeypatch.setenv("ATLAS_FEDERATION_DB_PATH", str(db_path))

    app = create_app()
    client = TestClient(app, raise_server_exceptions=False)
    for node_id in ("p_node_1", "p_node_2"):
        assert (
            client.post(
                "/api/v1/mesh/peers",
                json={
                    "node_id": node_id,
                    "tenant_id": "t_probe_rb",
                    "endpoint": f"https://{node_id}.example",
                    "capabilities": ["cpu"],
                },
            ).status_code
            == 200
        )

    fed_state = app.state.federation_state
    fed_state.mesh_registry._nodes["p_node_1"].last_heartbeat = 1.0
    fed_state.mesh_registry._nodes["p_node_1"].missed_heartbeats = 2

    def _fail_atomic_update(**_kwargs: object) -> None:
        raise sqlite3.OperationalError("simulated probe write failure")

    monkeypatch.setattr(fed_state.storage, "atomic_update", _fail_atomic_update)
    res = client.post("/api/v1/mesh/probe")
    assert res.status_code == 500
    # In-memory node status and missed_heartbeats must have rolled back.
    assert fed_state.mesh_registry._nodes["p_node_1"].status == MeshNodeStatus.HEALTHY
    assert fed_state.mesh_registry._nodes["p_node_1"].missed_heartbeats == 2
