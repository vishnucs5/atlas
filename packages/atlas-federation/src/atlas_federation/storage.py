"""Durable SQLite WAL persistence adapter for Phase 18 Federation & Mesh state.

Stores federated SLA task contracts, mesh peer registrations, monotonically
fenced task leases, and blinded Merkle lineage commitment nodes. Signing
secrets and raw private reasoning payloads are never persisted here.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from atlas_federation.contract import FederatedTaskContract, FederationContractStatus
from atlas_federation.lineage import BlindedLineageNode


class FederationMeshStorage:
    """Thread-safe SQLite WAL storage for Phase 18 contracts, mesh peers, leases, and lineage."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        if self.db_path == ":memory:":
            # Keep a persistent connection so in-memory tables survive across method calls.
            self._conn = self._open_connection()
        self.initialize()

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        if self.db_path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def _get_connection(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        return self._open_connection()

    def initialize(self) -> None:
        """Create relational tables matching migrations/021_phase18_federation_and_mesh.sql."""
        with self._lock:
            conn = self._get_connection()
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS federation_task_contracts (
                contract_id TEXT PRIMARY KEY,
                initiating_tenant TEXT NOT NULL,
                executing_tenant TEXT NOT NULL,
                task_type TEXT NOT NULL,
                input_schema TEXT NOT NULL DEFAULT '{}',
                output_schema TEXT NOT NULL DEFAULT '{}',
                max_duration_seconds REAL NOT NULL,
                sla_timeout_penalty_usd REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL,
                initiator_signature TEXT NOT NULL DEFAULT '',
                executor_signature TEXT NOT NULL DEFAULT '',
                valid_from REAL NOT NULL,
                valid_until REAL NOT NULL,
                termination_reason TEXT NOT NULL DEFAULT '',
                schema_version TEXT NOT NULL DEFAULT '1.0'
            );

            CREATE INDEX IF NOT EXISTS idx_fed_contracts_tenants
                ON federation_task_contracts(initiating_tenant, executing_tenant);

            CREATE INDEX IF NOT EXISTS idx_fed_contracts_status
                ON federation_task_contracts(status);

            CREATE TABLE IF NOT EXISTS mesh_peers (
                node_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                capabilities TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'HEALTHY',
                last_heartbeat REAL NOT NULL,
                missed_heartbeats INTEGER NOT NULL DEFAULT 0,
                active_tasks INTEGER NOT NULL DEFAULT 0,
                max_concurrency INTEGER NOT NULL DEFAULT 10
            );

            CREATE INDEX IF NOT EXISTS idx_mesh_peers_tenant_status
                ON mesh_peers(tenant_id, status);

            CREATE TABLE IF NOT EXISTS mesh_task_leases (
                task_id TEXT PRIMARY KEY,
                node_id TEXT NOT NULL REFERENCES mesh_peers(node_id) ON DELETE RESTRICT,
                fencing_token INTEGER NOT NULL,
                required_capabilities TEXT NOT NULL DEFAULT '[]',
                assigned_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_mesh_leases_node
                ON mesh_task_leases(node_id);

            CREATE TABLE IF NOT EXISTS federation_blinded_lineage_nodes (
                node_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                blinded_label TEXT NOT NULL,
                salted_commitment TEXT NOT NULL,
                timestamp REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_blinded_lineage_org_tenant
                ON federation_blinded_lineage_nodes(organization_id, tenant_id);
            """)
            conn.commit()
            if self._conn is None:
                conn.close()

    def close(self) -> None:
        """Close the underlying connection when using an in-memory database."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # ── Federated Task Contracts ─────────────────────────────────────────────

    def save_contract(self, contract: FederatedTaskContract) -> None:
        """Insert or update a federated SLA task contract."""
        with self._lock:
            conn = self._get_connection()
            try:
                conn.execute(
                    """
                    INSERT INTO federation_task_contracts (
                        contract_id, initiating_tenant, executing_tenant, task_type,
                        input_schema, output_schema, max_duration_seconds,
                        sla_timeout_penalty_usd, status, initiator_signature,
                        executor_signature, valid_from, valid_until,
                        termination_reason, schema_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(contract_id) DO UPDATE SET
                        status = excluded.status,
                        initiator_signature = excluded.initiator_signature,
                        executor_signature = excluded.executor_signature,
                        termination_reason = excluded.termination_reason;
                    """,
                    (
                        contract.contract_id,
                        contract.initiating_tenant,
                        contract.executing_tenant,
                        contract.task_type,
                        json.dumps(contract.input_schema),
                        json.dumps(contract.output_schema),
                        contract.max_duration_seconds,
                        contract.sla_timeout_penalty_usd,
                        contract.status.value,
                        contract.initiator_signature,
                        contract.executor_signature,
                        contract.valid_from,
                        contract.valid_until,
                        contract.termination_reason,
                        contract.schema_version,
                    ),
                )
                conn.commit()
            finally:
                if self._conn is None:
                    conn.close()

    def get_contract(self, contract_id: str) -> FederatedTaskContract | None:
        """Load a federated task contract by ID."""
        with self._lock:
            conn = self._get_connection()
            try:
                row = conn.execute(
                    "SELECT * FROM federation_task_contracts WHERE contract_id = ?;",
                    (contract_id,),
                ).fetchone()
            finally:
                if self._conn is None:
                    conn.close()
        if row is None:
            return None
        return self._row_to_contract(row)

    def list_contracts(self, tenant_id: str | None = None) -> list[FederatedTaskContract]:
        """List persisted contracts, optionally filtered by participating tenant."""
        with self._lock:
            conn = self._get_connection()
            try:
                if tenant_id is None:
                    rows = conn.execute(
                        "SELECT * FROM federation_task_contracts ORDER BY valid_from ASC;"
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT * FROM federation_task_contracts
                        WHERE initiating_tenant = ? OR executing_tenant = ?
                        ORDER BY valid_from ASC;
                        """,
                        (tenant_id, tenant_id),
                    ).fetchall()
            finally:
                if self._conn is None:
                    conn.close()
        return [self._row_to_contract(r) for r in rows]

    @staticmethod
    def _row_to_contract(row: sqlite3.Row) -> FederatedTaskContract:
        return FederatedTaskContract(
            contract_id=row["contract_id"],
            initiating_tenant=row["initiating_tenant"],
            executing_tenant=row["executing_tenant"],
            task_type=row["task_type"],
            input_schema=json.loads(row["input_schema"]),
            output_schema=json.loads(row["output_schema"]),
            max_duration_seconds=float(row["max_duration_seconds"]),
            sla_timeout_penalty_usd=float(row["sla_timeout_penalty_usd"]),
            status=FederationContractStatus(row["status"]),
            initiator_signature=row["initiator_signature"],
            executor_signature=row["executor_signature"],
            valid_from=float(row["valid_from"]),
            valid_until=float(row["valid_until"]),
            termination_reason=row["termination_reason"],
            schema_version=row["schema_version"],
        )

    # ── Mesh Peers & Monotonically Fenced Leases ─────────────────────────────

    def save_mesh_peer(
        self,
        *,
        node_id: str,
        tenant_id: str,
        endpoint: str,
        capabilities: list[str],
        status: str,
        last_heartbeat: float,
        missed_heartbeats: int = 0,
        active_tasks: int = 0,
        max_concurrency: int = 10,
    ) -> None:
        """Persist or update a mesh peer node."""
        with self._lock:
            conn = self._get_connection()
            try:
                conn.execute(
                    """
                    INSERT INTO mesh_peers (
                        node_id, tenant_id, endpoint, capabilities, status,
                        last_heartbeat, missed_heartbeats, active_tasks, max_concurrency
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(node_id) DO UPDATE SET
                        endpoint = excluded.endpoint,
                        capabilities = excluded.capabilities,
                        status = excluded.status,
                        last_heartbeat = excluded.last_heartbeat,
                        missed_heartbeats = excluded.missed_heartbeats,
                        active_tasks = excluded.active_tasks,
                        max_concurrency = excluded.max_concurrency;
                    """,
                    (
                        node_id,
                        tenant_id,
                        endpoint,
                        json.dumps(capabilities),
                        status,
                        last_heartbeat,
                        missed_heartbeats,
                        active_tasks,
                        max_concurrency,
                    ),
                )
                conn.commit()
            finally:
                if self._conn is None:
                    conn.close()

    def list_mesh_peers(self) -> list[dict[str, object]]:
        """List all persisted mesh peers."""
        with self._lock:
            conn = self._get_connection()
            try:
                rows = conn.execute("SELECT * FROM mesh_peers ORDER BY node_id ASC;").fetchall()
            finally:
                if self._conn is None:
                    conn.close()
        return [
            {
                "node_id": r["node_id"],
                "tenant_id": r["tenant_id"],
                "endpoint": r["endpoint"],
                "capabilities": json.loads(r["capabilities"]),
                "status": r["status"],
                "last_heartbeat": float(r["last_heartbeat"]),
                "missed_heartbeats": int(r["missed_heartbeats"]),
                "active_tasks": int(r["active_tasks"]),
                "max_concurrency": int(r["max_concurrency"]),
            }
            for r in rows
        ]

    def save_mesh_lease(
        self,
        *,
        task_id: str,
        node_id: str,
        fencing_token: int,
        required_capabilities: list[str],
        assigned_at: float,
    ) -> None:
        """Persist a mesh task lease, rejecting stale/non-monotonic fencing tokens."""
        with self._lock:
            conn = self._get_connection()
            try:
                existing = conn.execute(
                    "SELECT fencing_token FROM mesh_task_leases WHERE task_id = ?;",
                    (task_id,),
                ).fetchone()
                if existing is not None and fencing_token <= int(existing["fencing_token"]):
                    raise ValueError(
                        f"Stale fencing token {fencing_token} <= {existing['fencing_token']} for '{task_id}'."
                    )
                conn.execute(
                    """
                    INSERT INTO mesh_task_leases (
                        task_id, node_id, fencing_token, required_capabilities, assigned_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(task_id) DO UPDATE SET
                        node_id = excluded.node_id,
                        fencing_token = excluded.fencing_token,
                        required_capabilities = excluded.required_capabilities,
                        assigned_at = excluded.assigned_at;
                    """,
                    (
                        task_id,
                        node_id,
                        fencing_token,
                        json.dumps(required_capabilities),
                        assigned_at,
                    ),
                )
                conn.commit()
            finally:
                if self._conn is None:
                    conn.close()

    def get_mesh_lease(self, task_id: str) -> dict[str, object] | None:
        """Fetch a persisted mesh task lease by task ID."""
        with self._lock:
            conn = self._get_connection()
            try:
                row = conn.execute(
                    "SELECT * FROM mesh_task_leases WHERE task_id = ?;", (task_id,)
                ).fetchone()
            finally:
                if self._conn is None:
                    conn.close()
        if row is None:
            return None
        return {
            "task_id": row["task_id"],
            "node_id": row["node_id"],
            "fencing_token": int(row["fencing_token"]),
            "required_capabilities": json.loads(row["required_capabilities"]),
            "assigned_at": float(row["assigned_at"]),
        }

    # ── Blinded Merkle Lineage Nodes ─────────────────────────────────────────

    def save_blinded_lineage_node(self, organization_id: str, node: BlindedLineageNode) -> None:
        """Persist a blinded commitment node (never stores raw private reasoning)."""
        with self._lock:
            conn = self._get_connection()
            try:
                conn.execute(
                    """
                    INSERT INTO federation_blinded_lineage_nodes (
                        node_id, organization_id, tenant_id, blinded_label,
                        salted_commitment, timestamp
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(node_id) DO NOTHING;
                    """,
                    (
                        node.node_id,
                        organization_id,
                        node.tenant_id,
                        node.blinded_label,
                        node.salted_commitment,
                        node.timestamp,
                    ),
                )
                conn.commit()
            finally:
                if self._conn is None:
                    conn.close()

    def list_blinded_lineage_nodes(self, organization_id: str) -> list[BlindedLineageNode]:
        """List blinded Merkle commitment nodes for an organization."""
        with self._lock:
            conn = self._get_connection()
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM federation_blinded_lineage_nodes
                    WHERE organization_id = ?
                    ORDER BY timestamp ASC;
                    """,
                    (organization_id,),
                ).fetchall()
            finally:
                if self._conn is None:
                    conn.close()
        return [
            BlindedLineageNode(
                node_id=r["node_id"],
                tenant_id=r["tenant_id"],
                blinded_label=r["blinded_label"],
                salted_commitment=r["salted_commitment"],
                timestamp=float(r["timestamp"]),
            )
            for r in rows
        ]
