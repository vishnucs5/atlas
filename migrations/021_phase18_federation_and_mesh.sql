-- Migration 021: Phase 18 Multi-Organization Federation & Self-Healing Agent Mesh
-- Purpose: Durable PostgreSQL schema for federated SLA task contracts, mesh peer registry,
-- monotonically fenced mesh task leases, and blinded Merkle lineage commitments.

-- 1. Federated Multi-Organization SLA Task Contracts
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

-- 2. Self-Healing Agent Mesh Peer Registry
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

-- 3. Monotonically Fenced Mesh Task Leases
CREATE TABLE IF NOT EXISTS mesh_task_leases (
    task_id VARCHAR(128) PRIMARY KEY,
    node_id VARCHAR(128) NOT NULL REFERENCES mesh_peers(node_id) ON DELETE RESTRICT,
    fencing_token BIGINT NOT NULL,
    required_capabilities JSONB NOT NULL DEFAULT '[]'::jsonb,
    assigned_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mesh_leases_node
    ON mesh_task_leases(node_id);

-- 4. Blinded Merkle Lineage Commitment Nodes (zero raw private reasoning stored)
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

-- 5. Monotonic Fencing & Mesh Metadata High-Water Marks
CREATE TABLE IF NOT EXISTS mesh_metadata (
    key VARCHAR(128) PRIMARY KEY,
    value TEXT NOT NULL
);
