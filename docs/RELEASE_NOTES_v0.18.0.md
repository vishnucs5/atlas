# ATLAS CLI v0.18.0 Release Notes

**Release Date:** 2026-12-31  
**Release Version:** `v0.18.0`  
**Build Targets:** `atlas_cli-0.18.0-py3-none-any.whl`, `atlas_cli-0.18.0.tar.gz`  
**Security Gate:** **PASS** — 37 locked runtime packages scanned via `pip-audit`, 0 CVEs

---

## Highlights

### 1. Phase 18: Multi-Organization Federation & Self-Healing Agent Mesh
- **Decentralized Task Contracts (`atlas_federation.contract`)**: Dual HMAC-SHA256 signed SLA contracts with strict schema validation, bool/int guards, expiry enforcement, SLA timeout penalty evaluation, and `DifferentialPrivacyFilter` egress field redaction.
- **Zero-Trust Cross-Tenant Mesh Gateway (`atlas_federation.cross_org_gateway`)**: Strict W3C-compatible ATLAS DID validation, 30s TTL + nonce + monotonic sequence replay protection, reciprocal dual-custody `ActionFirewall` authorization, and automatic peer quarantine on repeated security violations.
- **Self-Healing Gossip Mesh (`packages/atlas-mesh`)**: New workspace package featuring per-tenant Sybil enrollment caps, gossip probe retirement after 3 missed heartbeats, automatic task failover with strictly monotonic fencing tokens, stale commit rejection, and Byzantine fault-tolerant quorum verification (`> 2n/3`).
- **Blinded Merkle Lineage (`atlas_federation.lineage`)**: CSPRNG-salted SHA-256 commitment trees, signed redacted export bundles, Merkle inclusion proofs, selective disclosure verification, and tamper detection.
- **REST API & CLI Control**: Added `/api/v1/federation/*` and `/api/v1/mesh/*` FastAPI routes plus `atlas federation contract [propose|list]` and `atlas mesh peers [register|list|probe]`.
- **Durable Persistence**: Added PostgreSQL migration `migrations/021_phase18_federation_and_mesh.sql` and thread-safe SQLite WAL adapter `FederationMeshStorage`.

### 2. Reliability Hardening & Release Gate
- Fail-closed DNS validation in `ActionFirewall`.
- Typed, sanitized `ModelRouter` error handling blocking paid fallback on free-only routes.
- Disabled legacy plaintext workspace config credential fallback; removed token-fragment masking diagnostics.
- Extracted `RuntimeSubsystemBuilder` composition root from `ProductionRuntime`.
- Added configurable `EvaluationWeights` (`explicit > env > config > defaults`) with fail-closed validation and finite numeric checks.
- Added deterministic release evaluation gate (`config/evaluations/agent_baseline.yaml`, `scripts/run_agent_evals.py`).
- Added Oracle Always Free VM deployment preflight (`deploy/cloud/preflight-vm.sh`, `deploy/cloud/ORACLE_ALWAYS_FREE.md`).

### 3. Supply-Chain & Packaging Improvements
- `scripts/generate_sbom.py` now dynamically reads the `atlas-cli` version from `apps/cli/pyproject.toml`.
- CycloneDX v1.5 SBOM covers **82 components** (`reports/release/atlas-cli-sbom.json`).

---

## Verified Release Artifacts & SHA-256 Checksums

| Artifact | SHA-256 |
| :--- | :--- |
| `atlas_cli-0.18.0-py3-none-any.whl` | `89d9d78278a05769f5ddcd3c92a0f81cbcfb9f945533d6465b47b7de7ea64a59` |
| `atlas_cli-0.18.0.tar.gz` | `3201f930574f7d441b6176e6cf5aeaca9ed3f32591db25ca868d29989b664e99` |
| `atlas-cli-sbom.json` | `5a5c6e3e2b962683fe4a90ef393a529fb96a96d7c53ae8c76a421b9338a3d88a` |
| `benchmark_results.json` | `223ea0803d11ca16105a4c4223cbc65b657da304160a1621fe182740734496e9` |

---

## Installation

```sh
pip install dist/atlas_cli-0.18.0-py3-none-any.whl
atlas --version
```
