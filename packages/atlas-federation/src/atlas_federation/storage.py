"""Durable SQLite WAL and PostgreSQL persistence adapter for Phase 18 Federation & Mesh state.

Stores federated SLA task contracts, mesh peer registrations, monotonically
fenced task leases, and blinded Merkle lineage commitment nodes. Signing
secrets and raw private reasoning payloads are never persisted here.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from atlas_federation.contract import FederatedTaskContract, FederationContractStatus
from atlas_federation.lineage import BlindedLineageNode

FENCING_COUNTER_KEY = "fencing_counter"
_PG_FENCING_LOCK_KEY = 4815162342

_SQLITE_SCHEMA_DDL = """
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

CREATE TABLE IF NOT EXISTS mesh_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_POSTGRES_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS federation_task_contracts (
    contract_id VARCHAR(64) PRIMARY KEY,
    initiating_tenant VARCHAR(128) NOT NULL,
    executing_tenant VARCHAR(128) NOT NULL,
    task_type VARCHAR(128) NOT NULL,
    input_schema JSONB NOT NULL DEFAULT '{}'::jsonb,
    output_schema JSONB NOT NULL DEFAULT '{}'::jsonb,
    max_duration_seconds DOUBLE PRECISION NOT NULL,
    sla_timeout_penalty_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    status VARCHAR(32) NOT NULL,
    initiator_signature VARCHAR(256) NOT NULL DEFAULT '',
    executor_signature VARCHAR(256) NOT NULL DEFAULT '',
    valid_from DOUBLE PRECISION NOT NULL,
    valid_until DOUBLE PRECISION NOT NULL,
    termination_reason TEXT NOT NULL DEFAULT '',
    schema_version VARCHAR(16) NOT NULL DEFAULT '1.0'
);

CREATE INDEX IF NOT EXISTS idx_fed_contracts_tenants
    ON federation_task_contracts(initiating_tenant, executing_tenant);

CREATE INDEX IF NOT EXISTS idx_fed_contracts_status
    ON federation_task_contracts(status);

CREATE TABLE IF NOT EXISTS mesh_peers (
    node_id VARCHAR(128) PRIMARY KEY,
    tenant_id VARCHAR(128) NOT NULL,
    endpoint VARCHAR(512) NOT NULL,
    capabilities JSONB NOT NULL DEFAULT '[]'::jsonb,
    status VARCHAR(32) NOT NULL DEFAULT 'HEALTHY',
    last_heartbeat DOUBLE PRECISION NOT NULL,
    missed_heartbeats INTEGER NOT NULL DEFAULT 0,
    active_tasks INTEGER NOT NULL DEFAULT 0,
    max_concurrency INTEGER NOT NULL DEFAULT 10
);

CREATE INDEX IF NOT EXISTS idx_mesh_peers_tenant_status
    ON mesh_peers(tenant_id, status);

CREATE TABLE IF NOT EXISTS mesh_task_leases (
    task_id VARCHAR(128) PRIMARY KEY,
    node_id VARCHAR(128) NOT NULL REFERENCES mesh_peers(node_id) ON DELETE RESTRICT,
    fencing_token BIGINT NOT NULL,
    required_capabilities JSONB NOT NULL DEFAULT '[]'::jsonb,
    assigned_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mesh_leases_node
    ON mesh_task_leases(node_id);

CREATE TABLE IF NOT EXISTS federation_blinded_lineage_nodes (
    node_id VARCHAR(64) PRIMARY KEY,
    organization_id VARCHAR(128) NOT NULL,
    tenant_id VARCHAR(128) NOT NULL,
    blinded_label VARCHAR(255) NOT NULL,
    salted_commitment VARCHAR(64) NOT NULL,
    timestamp DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_blinded_lineage_org_tenant
    ON federation_blinded_lineage_nodes(organization_id, tenant_id);

CREATE TABLE IF NOT EXISTS mesh_metadata (
    key VARCHAR(128) PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _decode_json(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    return json.loads(str(value))


class _BackendSession:
    """Uniform SQL execution helper across SQLite and PostgreSQL transactions."""

    def __init__(self, conn: Any, *, is_postgres: bool, cursor: Any = None) -> None:
        self._conn = conn
        self._is_postgres = is_postgres
        self._cursor = cursor

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> Any:
        sql = query.replace("?", "%s") if self._is_postgres else query
        if self._is_postgres:
            self._cursor.execute(sql, params)
            return self._cursor
        return self._conn.execute(sql, params)

    def fetchone(self, query: str, params: tuple[Any, ...] = ()) -> Mapping[str, Any] | None:
        cur = self.execute(query, params)
        return cur.fetchone()

    def fetchall(self, query: str, params: tuple[Any, ...] = ()) -> list[Mapping[str, Any]]:
        cur = self.execute(query, params)
        return list(cur.fetchall())


class FederationMeshStorage:
    """Thread-safe SQLite WAL and PostgreSQL storage for Phase 18 contracts, mesh, and lineage."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        postgres_url: str | None = None,
    ) -> None:
        self.db_path = str(db_path)
        self.postgres_url: str | None = None
        if postgres_url:
            if not postgres_url.startswith(("postgresql://", "postgres://")):
                raise ValueError("postgres_url must start with 'postgresql://' or 'postgres://'.")
            self.postgres_url = postgres_url

        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._pool: Any = None

        if self.postgres_url:
            from psycopg_pool import ConnectionPool

            self._pool = ConnectionPool(self.postgres_url, min_size=1, max_size=5, open=True)
        elif self.db_path == ":memory:":
            # Keep a persistent connection so in-memory tables survive across method calls.
            self._conn = self._open_sqlite_connection()

        self.initialize()

    @property
    def is_postgres(self) -> bool:
        """Return whether this storage instance is backed by PostgreSQL."""
        return self.postgres_url is not None

    def _open_sqlite_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        if self.db_path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def _get_sqlite_connection(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        return self._open_sqlite_connection()

    @contextmanager
    def _tx(self, *, immediate: bool = False, read_only: bool = False) -> Iterator[_BackendSession]:
        """Run operations inside a SQLite or PostgreSQL transaction."""
        with self._lock:
            if self.is_postgres:
                from psycopg.rows import dict_row

                with self._pool.connection() as conn:
                    with conn.cursor(row_factory=dict_row) as cur:
                        session = _BackendSession(conn, is_postgres=True, cursor=cur)
                        try:
                            if immediate:
                                cur.execute(
                                    "SELECT pg_advisory_xact_lock(%s);", (_PG_FENCING_LOCK_KEY,)
                                )
                            yield session
                            if not read_only:
                                conn.commit()
                        except Exception:
                            conn.rollback()
                            raise
            else:
                conn = self._get_sqlite_connection()
                session = _BackendSession(conn, is_postgres=False)
                try:
                    if immediate and not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE;")
                    yield session
                    if not read_only:
                        conn.commit()
                except Exception:
                    if not read_only:
                        conn.rollback()
                    raise
                finally:
                    if self._conn is None:
                        conn.close()

    def initialize(self) -> None:
        """Create relational tables matching migrations/021_phase18_federation_and_mesh.sql."""
        with self._lock:
            if self.is_postgres:
                with self._pool.connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(_POSTGRES_SCHEMA_DDL)
                    conn.commit()
            else:
                conn = self._get_sqlite_connection()
                try:
                    conn.executescript(_SQLITE_SCHEMA_DDL)
                    conn.commit()
                finally:
                    if self._conn is None:
                        conn.close()

    def close(self) -> None:
        """Close the underlying connection or pool."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            if self._pool is not None:
                self._pool.close()
                self._pool = None

    # ── Federated Task Contracts ─────────────────────────────────────────────

    def save_contract(self, contract: FederatedTaskContract) -> None:
        """Insert or update a federated SLA task contract."""
        with self._tx() as db:
            db.execute(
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

    def get_contract(self, contract_id: str) -> FederatedTaskContract | None:
        """Load a federated task contract by ID."""
        with self._tx(read_only=True) as db:
            row = db.fetchone(
                "SELECT * FROM federation_task_contracts WHERE contract_id = ?;",
                (contract_id,),
            )
        if row is None:
            return None
        return self._row_to_contract(row)

    def list_contracts(self, tenant_id: str | None = None) -> list[FederatedTaskContract]:
        """List persisted contracts, optionally filtered by participating tenant."""
        with self._tx(read_only=True) as db:
            if tenant_id is None:
                rows = db.fetchall(
                    "SELECT * FROM federation_task_contracts ORDER BY valid_from ASC;"
                )
            else:
                rows = db.fetchall(
                    """
                    SELECT * FROM federation_task_contracts
                    WHERE initiating_tenant = ? OR executing_tenant = ?
                    ORDER BY valid_from ASC;
                    """,
                    (tenant_id, tenant_id),
                )
        return [self._row_to_contract(r) for r in rows]

    @staticmethod
    def _row_to_contract(row: Mapping[str, Any]) -> FederatedTaskContract:
        return FederatedTaskContract(
            contract_id=str(row["contract_id"]),
            initiating_tenant=str(row["initiating_tenant"]),
            executing_tenant=str(row["executing_tenant"]),
            task_type=str(row["task_type"]),
            input_schema=_decode_json(row["input_schema"]),
            output_schema=_decode_json(row["output_schema"]),
            max_duration_seconds=float(row["max_duration_seconds"]),
            sla_timeout_penalty_usd=float(row["sla_timeout_penalty_usd"]),
            status=FederationContractStatus(str(row["status"])),
            initiator_signature=str(row["initiator_signature"]),
            executor_signature=str(row["executor_signature"]),
            valid_from=float(row["valid_from"]),
            valid_until=float(row["valid_until"]),
            termination_reason=str(row["termination_reason"]),
            schema_version=str(row["schema_version"]),
        )

    # ── Mesh Peers, Metadata & Monotonically Fenced Leases ───────────────────

    @staticmethod
    def _read_metadata_locked(db: _BackendSession, key: str) -> str | None:
        row = db.fetchone("SELECT value FROM mesh_metadata WHERE key = ?;", (key,))
        if row is None:
            return None
        return str(row["value"])

    @staticmethod
    def _write_metadata_locked(db: _BackendSession, key: str, value: str) -> None:
        db.execute(
            """
            INSERT INTO mesh_metadata (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value;
            """,
            (key, value),
        )

    @classmethod
    def _read_fencing_counter_locked(cls, db: _BackendSession) -> int:
        raw_value = cls._read_metadata_locked(db, FENCING_COUNTER_KEY)
        stored = 0
        if raw_value is not None:
            try:
                stored = int(raw_value)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid persisted '{FENCING_COUNTER_KEY}' metadata value: {raw_value!r}."
                ) from exc
            if stored < 0:
                raise ValueError(
                    f"Persisted '{FENCING_COUNTER_KEY}' metadata value cannot be negative: {stored}."
                )
        row = db.fetchone(
            "SELECT COALESCE(MAX(fencing_token), 0) AS max_token FROM mesh_task_leases;"
        )
        max_active = int(row["max_token"]) if row is not None else 0
        return max(stored, max_active)

    @classmethod
    def _advance_fencing_counter_locked(cls, db: _BackendSession, min_value: int) -> int:
        if min_value < 0:
            raise ValueError(f"Fencing counter cannot be negative: {min_value}.")
        current = cls._read_fencing_counter_locked(db)
        new_value = max(current, min_value)
        raw_stored = cls._read_metadata_locked(db, FENCING_COUNTER_KEY)
        if raw_stored is None or int(raw_stored) < new_value:
            cls._write_metadata_locked(db, FENCING_COUNTER_KEY, str(new_value))
        return new_value

    @staticmethod
    def _upsert_mesh_peer_locked(
        db: _BackendSession,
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
        db.execute(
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

    @classmethod
    def _upsert_mesh_lease_locked(
        cls,
        db: _BackendSession,
        *,
        task_id: str,
        node_id: str,
        fencing_token: int,
        required_capabilities: list[str],
        assigned_at: float,
    ) -> None:
        existing = db.fetchone(
            "SELECT fencing_token FROM mesh_task_leases WHERE task_id = ?;",
            (task_id,),
        )
        if existing is not None and fencing_token <= int(existing["fencing_token"]):
            raise ValueError(
                f"Stale fencing token {fencing_token} <= {existing['fencing_token']} for '{task_id}'."
            )
        db.execute(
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
        cls._advance_fencing_counter_locked(db, fencing_token)

    @classmethod
    def _delete_mesh_lease_locked(cls, db: _BackendSession, task_id: str) -> bool:
        existing = db.fetchone(
            "SELECT fencing_token FROM mesh_task_leases WHERE task_id = ?;",
            (task_id,),
        )
        if existing is not None:
            cls._advance_fencing_counter_locked(db, int(existing["fencing_token"]))
        cursor = db.execute("DELETE FROM mesh_task_leases WHERE task_id = ?;", (task_id,))
        return cursor.rowcount > 0

    def get_metadata(self, key: str) -> str | None:
        """Fetch a persisted mesh metadata value by key."""
        with self._tx(read_only=True) as db:
            return self._read_metadata_locked(db, key)

    def set_metadata(self, key: str, value: str) -> None:
        """Persist a mesh metadata key/value entry (never store secrets here)."""
        with self._tx() as db:
            self._write_metadata_locked(db, key, value)

    def get_fencing_counter(self) -> int:
        """Return the monotonic fencing counter high-water mark."""
        with self._tx(read_only=True) as db:
            return self._read_fencing_counter_locked(db)

    def set_fencing_counter(self, value: int) -> int:
        """Monotonically persist the fencing counter (never decreases below current value)."""
        if value < 0:
            raise ValueError(f"Fencing counter cannot be negative: {value}.")
        with self._tx(immediate=True) as db:
            return self._advance_fencing_counter_locked(db, value)

    def advance_fencing_counter(self, min_value: int | None = None) -> int:
        """Monotonically advance and persist the fencing counter."""
        if min_value is not None and min_value < 0:
            raise ValueError(f"Fencing counter cannot be negative: {min_value}.")
        with self._tx(immediate=True) as db:
            target = self._read_fencing_counter_locked(db) + 1 if min_value is None else min_value
            return self._advance_fencing_counter_locked(db, target)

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
        with self._tx() as db:
            self._upsert_mesh_peer_locked(
                db,
                node_id=node_id,
                tenant_id=tenant_id,
                endpoint=endpoint,
                capabilities=capabilities,
                status=status,
                last_heartbeat=last_heartbeat,
                missed_heartbeats=missed_heartbeats,
                active_tasks=active_tasks,
                max_concurrency=max_concurrency,
            )

    def list_mesh_peers(self) -> list[dict[str, object]]:
        """List all persisted mesh peers."""
        with self._tx(read_only=True) as db:
            rows = db.fetchall("SELECT * FROM mesh_peers ORDER BY node_id ASC;")
        return [
            {
                "node_id": str(r["node_id"]),
                "tenant_id": str(r["tenant_id"]),
                "endpoint": str(r["endpoint"]),
                "capabilities": _decode_json(r["capabilities"]),
                "status": str(r["status"]),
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
        with self._tx(immediate=True) as db:
            self._upsert_mesh_lease_locked(
                db,
                task_id=task_id,
                node_id=node_id,
                fencing_token=fencing_token,
                required_capabilities=required_capabilities,
                assigned_at=assigned_at,
            )

    def get_mesh_lease(self, task_id: str) -> dict[str, object] | None:
        """Fetch a persisted mesh task lease by task ID."""
        with self._tx(read_only=True) as db:
            row = db.fetchone("SELECT * FROM mesh_task_leases WHERE task_id = ?;", (task_id,))
        if row is None:
            return None
        return {
            "task_id": str(row["task_id"]),
            "node_id": str(row["node_id"]),
            "fencing_token": int(row["fencing_token"]),
            "required_capabilities": _decode_json(row["required_capabilities"]),
            "assigned_at": float(row["assigned_at"]),
        }

    def list_mesh_leases(self) -> list[dict[str, object]]:
        """List all active mesh task leases ordered by monotonic fencing token."""
        with self._tx(read_only=True) as db:
            rows = db.fetchall(
                """
                SELECT task_id, node_id, fencing_token, required_capabilities, assigned_at
                FROM mesh_task_leases
                ORDER BY fencing_token ASC;
                """
            )
        return [
            {
                "task_id": str(r["task_id"]),
                "node_id": str(r["node_id"]),
                "fencing_token": int(r["fencing_token"]),
                "required_capabilities": _decode_json(r["required_capabilities"]),
                "assigned_at": float(r["assigned_at"]),
            }
            for r in rows
        ]

    def delete_mesh_lease(self, task_id: str) -> bool:
        """Delete a mesh task lease without ever lowering the persisted fencing counter."""
        with self._tx(immediate=True) as db:
            return self._delete_mesh_lease_locked(db, task_id)

    def commit_mesh_lease(
        self,
        task_id: str,
        node_id: str | None = None,
        *,
        active_tasks: int | None = None,
        last_heartbeat: float | None = None,
        missed_heartbeats: int | None = None,
        status: str | None = None,
    ) -> bool:
        """Atomically preserve fencing counter, delete a committed lease, and update its peer."""
        with self._tx(immediate=True) as db:
            deleted = self._delete_mesh_lease_locked(db, task_id)
            if node_id is not None:
                assignments: list[str] = []
                params: list[object] = []
                if active_tasks is not None:
                    assignments.append("active_tasks = ?")
                    params.append(active_tasks)
                if last_heartbeat is not None:
                    assignments.append("last_heartbeat = ?")
                    params.append(last_heartbeat)
                if missed_heartbeats is not None:
                    assignments.append("missed_heartbeats = ?")
                    params.append(missed_heartbeats)
                if status is not None:
                    assignments.append("status = ?")
                    params.append(status)
                if assignments:
                    params.append(node_id)
                    db.execute(
                        f"UPDATE mesh_peers SET {', '.join(assignments)} WHERE node_id = ?;",
                        tuple(params),
                    )
            return deleted

    def atomic_update(
        self,
        *,
        peers: Sequence[Mapping[str, Any]] = (),
        leases: Sequence[Mapping[str, Any]] = (),
        deleted_lease_ids: Sequence[str] = (),
        fencing_counter: int | None = None,
    ) -> None:
        """Apply peer upserts, lease upserts/deletions, and counter advance in one transaction."""
        with self._tx(immediate=True) as db:
            for peer in peers:
                self._upsert_mesh_peer_locked(
                    db,
                    node_id=str(peer["node_id"]),
                    tenant_id=str(peer["tenant_id"]),
                    endpoint=str(peer["endpoint"]),
                    capabilities=list(peer["capabilities"]),
                    status=str(peer["status"]),
                    last_heartbeat=float(peer["last_heartbeat"]),
                    missed_heartbeats=int(peer.get("missed_heartbeats", 0)),
                    active_tasks=int(peer.get("active_tasks", 0)),
                    max_concurrency=int(peer.get("max_concurrency", 10)),
                )
            for lease in leases:
                self._upsert_mesh_lease_locked(
                    db,
                    task_id=str(lease["task_id"]),
                    node_id=str(lease["node_id"]),
                    fencing_token=int(lease["fencing_token"]),
                    required_capabilities=list(lease["required_capabilities"]),
                    assigned_at=float(lease["assigned_at"]),
                )
            for task_id in deleted_lease_ids:
                self._delete_mesh_lease_locked(db, task_id)
            if fencing_counter is not None:
                self._advance_fencing_counter_locked(db, fencing_counter)

    # ── Blinded Merkle Lineage Nodes ─────────────────────────────────────────

    def save_blinded_lineage_node(self, organization_id: str, node: BlindedLineageNode) -> None:
        """Persist a blinded commitment node (never stores raw private reasoning)."""
        with self._tx() as db:
            db.execute(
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

    def list_blinded_lineage_nodes(self, organization_id: str) -> list[BlindedLineageNode]:
        """List blinded Merkle commitment nodes for an organization."""
        with self._tx(read_only=True) as db:
            rows = db.fetchall(
                """
                SELECT * FROM federation_blinded_lineage_nodes
                WHERE organization_id = ?
                ORDER BY timestamp ASC;
                """,
                (organization_id,),
            )
        return [
            BlindedLineageNode(
                node_id=str(r["node_id"]),
                tenant_id=str(r["tenant_id"]),
                blinded_label=str(r["blinded_label"]),
                salted_commitment=str(r["salted_commitment"]),
                timestamp=float(r["timestamp"]),
            )
            for r in rows
        ]
