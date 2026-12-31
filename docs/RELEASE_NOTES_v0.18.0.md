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
| `atlas_cli-0.18.0-py3-none-any.whl` | `6eeccbd271cb3200bee2d2c23ae60d2ff46a3cac9abc14e5a5ba73eae9d17834` |
| `atlas_cli-0.18.0.tar.gz` | `c4925b91b1911f4f2fe08e66688927cffb579ced1e61e880593ed1486e0ae1f5` |
| `atlas-cli-sbom.json` | `bd3f7f83cca051018ab65851213807fbcefeb65af5bfde5311c673d34aebeb41` |
| `benchmark_results.json` | `223ea0803d11ca16105a4c4223cbc65b657da304160a1621fe182740734496e9` |

---

## Installation

```sh
pip install dist/atlas_cli-0.18.0-py3-none-any.whl
atlas --version
```
