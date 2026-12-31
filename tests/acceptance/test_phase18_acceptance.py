"""Phase 18 Acceptance Test Suite (FED18-01 through FED18-25).

Verifies Autonomous Multi-Organization Federation & Self-Healing Agent Mesh:
- M18.1 Decentralized task contracts, signatures, schema validation, SLA penalties
- M18.2 Zero-trust cross-tenant mesh gateway, DIDs, replay/TTL, dual Action Firewall
- M18.3 Self-healing gossip mesh, Sybil cap, task migration, monotonic fencing, BFT quorum
- M18.4 Blinded Merkle lineage, inclusion proofs, selective disclosure, tamper detection
- M18.5 Multi-org REST API & CLI control surface
- Constitution Rule 3: Zero external dependencies in atlas-core
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest
from atlas_api.main import app
from atlas_cli.main import main as cli_main
from atlas_core.contracts.policy import PolicyDecisionType, RiskLevel
from atlas_federation.contract import (
    ContractExpiredError,
    ContractNegotiator,
    ContractSignatureError,
    ContractStateError,
    ContractValidationError,
    DifferentialPrivacyFilter,
    FederationContractStatus,
)
from atlas_federation.cross_org_gateway import (
    CrossTenantMeshGateway,
    DelegationExpiredError,
    FirewallDeniedError,
    InvalidDIDError,
    PeerQuarantinedError,
    ReciprocalAuthError,
    ReplayAttackError,
    build_atlas_did,
)
from atlas_federation.lineage import BlindedMerkleLineage
from atlas_mesh.discovery import (
    ByzantineQuorumError,
    MeshNodeInfo,
    MeshNodeStatus,
    NoHealthyPeerError,
    SelfHealingMesh,
    StaleFencingTokenError,
    SybilLimitExceededError,
)
from atlas_policy.firewall import ActionFirewall, PolicyRule
from fastapi.testclient import TestClient

ORG_A_SECRET = "mock-org-a-signing-secret-01"
ORG_B_SECRET = "mock-org-b-signing-secret-02"


def _make_active_contract(
    negotiator: ContractNegotiator,
    *,
    now: float = 1_000.0,
    validity_seconds: float = 600.0,
    max_duration_seconds: float = 120.0,
    sla_penalty_usd: float = 250.0,
):
    contract = negotiator.propose(
        initiating_tenant="tenant_org_a",
        executing_tenant="tenant_org_b",
        task_type="invoice_reconciliation",
        input_schema={"invoice_id": "str", "amount_usd": "float"},
        output_schema={"settled": "bool", "reference": "str"},
        initiator_secret=ORG_A_SECRET,
        max_duration_seconds=max_duration_seconds,
        sla_timeout_penalty_usd=sla_penalty_usd,
        validity_seconds=validity_seconds,
        now=now,
    )
    contract = negotiator.countersign(
        contract, initiator_secret=ORG_A_SECRET, executor_secret=ORG_B_SECRET, now=now
    )
    return negotiator.activate(
        contract, initiator_secret=ORG_A_SECRET, executor_secret=ORG_B_SECRET, now=now
    )


# ── M18.1: Decentralized Task Contracts ────────────────────────────────────────


def test_fed18_01_contract_lifecycle_propose_countersign_activate() -> None:
    negotiator = ContractNegotiator()
    contract = _make_active_contract(negotiator)
    assert contract.status == FederationContractStatus.ACTIVE
    assert contract.initiator_signature.startswith("hmac_sha256:")
    assert contract.executor_signature.startswith("hmac_sha256:")


def test_fed18_02_contract_rejects_same_tenant() -> None:
    negotiator = ContractNegotiator()
    with pytest.raises(ContractValidationError, match="distinct tenants"):
        negotiator.propose(
            initiating_tenant="tenant_same",
            executing_tenant="tenant_same",
            task_type="noop",
            input_schema={},
            output_schema={},
            initiator_secret=ORG_A_SECRET,
        )


def test_fed18_03_contract_rejects_tampered_initiator_signature() -> None:
    negotiator = ContractNegotiator()
    contract = negotiator.propose(
        initiating_tenant="tenant_org_a",
        executing_tenant="tenant_org_b",
        task_type="claims_audit",
        input_schema={"claim_id": "str"},
        output_schema={"approved": "bool"},
        initiator_secret=ORG_A_SECRET,
    )
    contract.sla_timeout_penalty_usd = 9999.0  # Tamper after signing
    with pytest.raises(ContractSignatureError, match="Invalid initiator signature"):
        negotiator.countersign(
            contract, initiator_secret=ORG_A_SECRET, executor_secret=ORG_B_SECRET
        )


def test_fed18_04_contract_rejects_expired_activation_and_invalid_transitions() -> None:
    negotiator = ContractNegotiator()
    contract = negotiator.propose(
        initiating_tenant="tenant_org_a",
        executing_tenant="tenant_org_b",
        task_type="settlement",
        input_schema={},
        output_schema={},
        initiator_secret=ORG_A_SECRET,
        validity_seconds=10.0,
        now=100.0,
    )
    with pytest.raises(ContractStateError):
        negotiator.activate(
            contract, initiator_secret=ORG_A_SECRET, executor_secret=ORG_B_SECRET, now=105.0
        )
    with pytest.raises(ContractExpiredError):
        negotiator.countersign(
            contract, initiator_secret=ORG_A_SECRET, executor_secret=ORG_B_SECRET, now=200.0
        )


def test_fed18_05_contract_schema_validation_and_bool_int_guard() -> None:
    negotiator = ContractNegotiator()
    contract = _make_active_contract(negotiator)
    with pytest.raises(ContractValidationError, match="got bool"):
        negotiator.validate_inputs(
            contract, {"invoice_id": "inv_1", "amount_usd": True}, now=1010.0
        )
    with pytest.raises(ContractValidationError, match="missing required"):
        negotiator.validate_inputs(contract, {"invoice_id": "inv_1"}, now=1010.0)
    with pytest.raises(ContractValidationError, match="undeclared"):
        negotiator.validate_inputs(
            contract,
            {"invoice_id": "inv_1", "amount_usd": 42.5, "internal_margin": 0.9},
            now=1010.0,
        )


def test_fed18_06_contract_sla_timeout_penalty_calculation() -> None:
    negotiator = ContractNegotiator()
    contract = _make_active_contract(negotiator, max_duration_seconds=60.0, sla_penalty_usd=175.0)
    on_time = negotiator.validate_outputs(
        contract, {"settled": True, "reference": "ref_ok"}, elapsed_seconds=45.0
    )
    late = negotiator.validate_outputs(
        contract, {"settled": True, "reference": "ref_late"}, elapsed_seconds=90.0
    )
    assert on_time["sla_breached"] is False
    assert on_time["penalty_usd"] == 0.0
    assert late["sla_breached"] is True
    assert late["penalty_usd"] == 175.0


def test_fed18_07_differential_privacy_filter_strips_non_contract_fields() -> None:
    sanitized, stripped = DifferentialPrivacyFilter.redact_for_contract(
        {"invoice_id": "inv_9", "amount_usd": 100.0, "customer_ssn": "000", "cost_basis": 12.0},
        {"invoice_id": "str", "amount_usd": "float"},
    )
    assert sanitized == {"invoice_id": "inv_9", "amount_usd": 100.0}
    assert stripped == ["cost_basis", "customer_ssn"]


# ── M18.2: Zero-Trust Cross-Tenant Mesh Gateway ──────────────────────────────


def test_fed18_08_did_validation_enforces_strict_grammar() -> None:
    assert build_atlas_did("org-a", "tenant_1") == "did:atlas:org:org-a:tenant:tenant_1"
    with pytest.raises(InvalidDIDError):
        build_atlas_did("bad org!", "tenant_1")


def test_fed18_09_cross_org_dispatch_and_reciprocal_accept() -> None:
    negotiator = ContractNegotiator()
    contract = _make_active_contract(negotiator, now=1_000.0)
    gw_a = CrossTenantMeshGateway(
        organization_id="org_a", tenant_id="tenant_org_a", signing_secret=ORG_A_SECRET
    )
    gw_b = CrossTenantMeshGateway(
        organization_id="org_b", tenant_id="tenant_org_b", signing_secret=ORG_B_SECRET
    )
    delegation, stripped = gw_a.dispatch_delegation(
        contract=contract,
        negotiator=negotiator,
        target_gateway_did=gw_b.did,
        task_instance_id="pinst_18_01",
        inputs={"invoice_id": "inv_100", "amount_usd": 55.0, "internal_note": "secret"},
        allowed_action_types=["process.read_invoice"],
        context_merkle_root="a" * 64,
        now=1_005.0,
    )
    assert stripped == ["internal_note"]
    assert "internal_note" not in delegation.sanitized_inputs

    accepted = gw_b.accept_delegation(delegation, source_secret=ORG_A_SECRET, now=1_010.0)
    assert accepted.reciprocal_signature.startswith("ed25519_hmac:")
    assert gw_a.verify_reciprocal_receipt(accepted, ORG_B_SECRET) is True


def test_fed18_10_gateway_rejects_nonce_and_sequence_replay() -> None:
    negotiator = ContractNegotiator()
    contract = _make_active_contract(negotiator, now=1_000.0)
    gw_a = CrossTenantMeshGateway(
        organization_id="org_a", tenant_id="tenant_org_a", signing_secret=ORG_A_SECRET
    )
    gw_b = CrossTenantMeshGateway(
        organization_id="org_b", tenant_id="tenant_org_b", signing_secret=ORG_B_SECRET
    )
    d1, _ = gw_a.dispatch_delegation(
        contract=contract,
        negotiator=negotiator,
        target_gateway_did=gw_b.did,
        task_instance_id="t1",
        inputs={"invoice_id": "i1", "amount_usd": 1.0},
        allowed_action_types=["process.read_invoice"],
        context_merkle_root="b" * 64,
        now=1_001.0,
    )
    gw_b.accept_delegation(d1, source_secret=ORG_A_SECRET, now=1_002.0)

    with pytest.raises(ReplayAttackError, match="Nonce replay"):
        gw_b.accept_delegation(d1, source_secret=ORG_A_SECRET, now=1_003.0)

    # Fresh nonce with non-monotonic sequence number must also be rejected.
    replayed_seq = d1.model_copy(update={"nonce": "fresh_nonce_xyz"})
    with pytest.raises(ReplayAttackError, match="Non-monotonic sequence"):
        gw_b.accept_delegation(replayed_seq, source_secret=ORG_A_SECRET, now=1_004.0)


def test_fed18_11_gateway_rejects_expired_delegation_ttl() -> None:
    negotiator = ContractNegotiator()
    contract = _make_active_contract(negotiator, now=1_000.0)
    gw_a = CrossTenantMeshGateway(
        organization_id="org_a",
        tenant_id="tenant_org_a",
        signing_secret=ORG_A_SECRET,
        ttl_seconds=30.0,
    )
    gw_b = CrossTenantMeshGateway(
        organization_id="org_b", tenant_id="tenant_org_b", signing_secret=ORG_B_SECRET
    )
    delegation, _ = gw_a.dispatch_delegation(
        contract=contract,
        negotiator=negotiator,
        target_gateway_did=gw_b.did,
        task_instance_id="t_exp",
        inputs={"invoice_id": "i2", "amount_usd": 2.0},
        allowed_action_types=["process.read_invoice"],
        context_merkle_root="c" * 64,
        now=1_000.0,
    )
    with pytest.raises(DelegationExpiredError):
        gw_b.accept_delegation(delegation, source_secret=ORG_A_SECRET, now=1_031.0)


def test_fed18_12_gateway_dual_custody_firewall_blocks_destructive_actions() -> None:
    negotiator = ContractNegotiator()
    contract = _make_active_contract(negotiator, now=1_000.0)
    fw = ActionFirewall(
        rules=[
            PolicyRule(
                rule_id="deny_destructive_shell",
                name="Deny Destructive Shell",
                exact_action_type="shell.exec_destructive",
                decision=PolicyDecisionType.DENY,
                risk_level=RiskLevel.CRITICAL,
                description="Blocked by outbound federation policy",
            )
        ]
    )
    gw_a = CrossTenantMeshGateway(
        organization_id="org_a",
        tenant_id="tenant_org_a",
        signing_secret=ORG_A_SECRET,
        firewall=fw,
    )
    gw_b = CrossTenantMeshGateway(
        organization_id="org_b", tenant_id="tenant_org_b", signing_secret=ORG_B_SECRET
    )
    with pytest.raises(FirewallDeniedError, match="Outbound Action Firewall"):
        gw_a.dispatch_delegation(
            contract=contract,
            negotiator=negotiator,
            target_gateway_did=gw_b.did,
            task_instance_id="t_fw",
            inputs={"invoice_id": "i3", "amount_usd": 3.0},
            allowed_action_types=["shell.exec_destructive"],
            context_merkle_root="d" * 64,
            now=1_001.0,
        )


def test_fed18_13_gateway_inbound_firewall_blocks_even_valid_signed_dispatch() -> None:
    negotiator = ContractNegotiator()
    contract = _make_active_contract(negotiator, now=1_000.0)
    gw_a = CrossTenantMeshGateway(
        organization_id="org_a", tenant_id="tenant_org_a", signing_secret=ORG_A_SECRET
    )
    gw_b = CrossTenantMeshGateway(
        organization_id="org_b",
        tenant_id="tenant_org_b",
        signing_secret=ORG_B_SECRET,
        firewall=ActionFirewall(
            rules=[
                PolicyRule(
                    rule_id="deny_partner_write",
                    name="Deny Partner Restricted Write",
                    exact_action_type="partner.restricted_write",
                    decision=PolicyDecisionType.DENY,
                    risk_level=RiskLevel.HIGH,
                    description="Blocked by inbound partner policy",
                )
            ]
        ),
    )
    delegation, _ = gw_a.dispatch_delegation(
        contract=contract,
        negotiator=negotiator,
        target_gateway_did=gw_b.did,
        task_instance_id="t_fw_in",
        inputs={"invoice_id": "i4", "amount_usd": 4.0},
        allowed_action_types=["partner.restricted_write"],
        context_merkle_root="e" * 64,
        now=1_001.0,
    )
    with pytest.raises(FirewallDeniedError, match="Inbound Action Firewall"):
        gw_b.accept_delegation(delegation, source_secret=ORG_A_SECRET, now=1_002.0)


def test_fed18_14_gateway_quarantines_peer_after_repeated_forgeries() -> None:
    negotiator = ContractNegotiator()
    contract = _make_active_contract(negotiator, now=1_000.0)
    gw_a = CrossTenantMeshGateway(
        organization_id="org_a", tenant_id="tenant_org_a", signing_secret=ORG_A_SECRET
    )
    gw_b = CrossTenantMeshGateway(
        organization_id="org_b",
        tenant_id="tenant_org_b",
        signing_secret=ORG_B_SECRET,
        max_violations_before_quarantine=2,
    )
    d1, _ = gw_a.dispatch_delegation(
        contract=contract,
        negotiator=negotiator,
        target_gateway_did=gw_b.did,
        task_instance_id="t_q1",
        inputs={"invoice_id": "q1", "amount_usd": 1.0},
        allowed_action_types=["process.read_invoice"],
        context_merkle_root="f" * 64,
        now=1_001.0,
    )
    with pytest.raises(ReciprocalAuthError):
        gw_b.accept_delegation(d1, source_secret="wrong-secret-1", now=1_002.0)
    with pytest.raises(ReciprocalAuthError):
        gw_b.accept_delegation(d1, source_secret="wrong-secret-2", now=1_003.0)
    assert gw_b.is_quarantined(gw_a.did) is True
    with pytest.raises(PeerQuarantinedError):
        gw_b.accept_delegation(d1, source_secret=ORG_A_SECRET, now=1_004.0)


# ── M18.3: Self-Healing Gossip Mesh & BFT Quorum ─────────────────────────────


def test_fed18_15_mesh_sybil_enrollment_cap() -> None:
    mesh = SelfHealingMesh(max_nodes_per_tenant=2)
    mesh.register_node(MeshNodeInfo(node_id="n1", tenant_id="t_sybil", endpoint="https://n1"))
    mesh.register_node(MeshNodeInfo(node_id="n2", tenant_id="t_sybil", endpoint="https://n2"))
    with pytest.raises(SybilLimitExceededError):
        mesh.register_node(MeshNodeInfo(node_id="n3", tenant_id="t_sybil", endpoint="https://n3"))


def test_fed18_16_mesh_retires_node_after_3_missed_heartbeats_and_migrates_tasks() -> None:
    mesh = SelfHealingMesh(heartbeat_timeout_seconds=10.0, max_missed_heartbeats=3)
    mesh.register_node(
        MeshNodeInfo(node_id="n1", tenant_id="t1", endpoint="https://n1", capabilities=["gpu"]),
        now=100.0,
    )
    mesh.register_node(
        MeshNodeInfo(node_id="n2", tenant_id="t1", endpoint="https://n2", capabilities=["gpu"]),
        now=100.0,
    )
    lease = mesh.assign_task("task_mig_1", ["gpu"], now=100.0)
    assert lease.node_id == "n1"

    # Keep n2 healthy while n1 misses 3 probes.
    for tick in (115.0, 130.0, 145.0):
        mesh.record_heartbeat("n2", now=tick)
        report = mesh.run_gossip_probe(now=tick)

    assert "n1" in report["retired"]
    assert len(report["migrated"]) == 1
    assert report["migrated"][0]["to_node"] == "n2"
    new_lease = mesh.get_lease("task_mig_1")
    assert new_lease is not None
    assert new_lease.node_id == "n2"
    assert new_lease.fencing_token > lease.fencing_token

    # Stale retired worker cannot commit using old fencing token.
    with pytest.raises(StaleFencingTokenError):
        mesh.commit_task_result("task_mig_1", "n1", lease.fencing_token)

    committed = mesh.commit_task_result("task_mig_1", "n2", new_lease.fencing_token)
    assert committed.fencing_token == new_lease.fencing_token


def test_fed18_17_mesh_no_healthy_peer_raises_explicit_error() -> None:
    mesh = SelfHealingMesh()
    mesh.register_node(
        MeshNodeInfo(node_id="n1", tenant_id="t1", endpoint="https://n1", capabilities=["cpu"])
    )
    with pytest.raises(NoHealthyPeerError):
        mesh.assign_task("task_gpu_only", ["gpu"])


def test_fed18_18_byzantine_quorum_tolerates_one_third_faulty_nodes() -> None:
    # n = 4, f = 1: 3 agreeing + 1 malicious achieves quorum (3 >= 3).
    result = SelfHealingMesh.verify_byzantine_quorum(
        {
            "c1": {"allow": True},
            "c2": {"allow": True},
            "c3": {"allow": True},
            "c4": {"allow": False},
        },
        total_coordinators=4,
    )
    assert result["quorum_reached"] is True
    assert result["decision"] == {"allow": True}
    assert result["max_byzantine_faults"] == 1

    # 2 vs 2 split fails Byzantine quorum (2 < 3).
    with pytest.raises(ByzantineQuorumError, match="not reached"):
        SelfHealingMesh.verify_byzantine_quorum(
            {
                "c1": {"allow": True},
                "c2": {"allow": True},
                "c3": {"allow": False},
                "c4": {"allow": False},
            },
            total_coordinators=4,
        )


# ── M18.4: Blinded Merkle Lineage ────────────────────────────────────────────


def test_fed18_19_blinded_lineage_hides_private_payload_on_export() -> None:
    lineage = BlindedMerkleLineage(organization_id="org_a")
    secret_reasoning = {"strategy": "proprietary-pricing-model-v9", "margin": 0.42}
    lineage.record_decision(
        tenant_id="tenant_org_a",
        blinded_label="pricing_step_1",
        internal_payload=secret_reasoning,
    )
    lineage.record_decision(
        tenant_id="tenant_org_a",
        blinded_label="risk_step_2",
        internal_payload={"score": 98.1},
    )
    bundle = lineage.export_redacted_bundle(signing_secret=ORG_A_SECRET)
    serialized = bundle.model_dump_json()
    assert "proprietary-pricing-model-v9" not in serialized
    assert "0.42" not in serialized
    assert BlindedMerkleLineage.verify_bundle_signature(bundle, signing_secret=ORG_A_SECRET) is True


def test_fed18_20_blinded_lineage_inclusion_proof_and_selective_disclosure() -> None:
    lineage = BlindedMerkleLineage(organization_id="org_a")
    n1 = lineage.record_decision(
        tenant_id="t1", blinded_label="s1", internal_payload={"decision": "approve"}
    )
    lineage.record_decision(
        tenant_id="t1", blinded_label="s2", internal_payload={"decision": "confidential_alpha"}
    )
    lineage.record_decision(
        tenant_id="t1", blinded_label="s3", internal_payload={"decision": "confidential_beta"}
    )
    disclosure = lineage.create_selective_disclosure(n1.node_id)
    assert BlindedMerkleLineage.verify_selective_disclosure(**disclosure) is True

    # Tampering the disclosed payload invalidates commitment opening.
    assert (
        BlindedMerkleLineage.verify_selective_disclosure(
            payload={"decision": "tampered"},
            salt=disclosure["salt"],
            proof=disclosure["proof"],
        )
        is False
    )


def test_fed18_21_blinded_lineage_detects_bundle_tampering() -> None:
    lineage = BlindedMerkleLineage(organization_id="org_a")
    lineage.record_decision(tenant_id="t1", blinded_label="s1", internal_payload={"step": "ok"})
    bundle = lineage.export_redacted_bundle(signing_secret=ORG_A_SECRET)
    bundle.nodes[0].salted_commitment = "0" * 64
    assert (
        BlindedMerkleLineage.verify_bundle_signature(bundle, signing_secret=ORG_A_SECRET) is False
    )


# ── M18.5: Multi-Org REST API & CLI Control ──────────────────────────────────


def test_fed18_22_rest_api_contracts_end_to_end() -> None:
    client = TestClient(app)
    res_prop = client.post(
        "/api/v1/federation/contracts",
        headers={"X-Initiator-Secret": ORG_A_SECRET},
        json={
            "initiating_tenant": "api_tenant_a",
            "executing_tenant": "api_tenant_b",
            "task_type": "data_attestation",
            "input_schema": {"doc_hash": "str"},
            "output_schema": {"verified": "bool"},
        },
    )
    assert res_prop.status_code == 200
    cid = res_prop.json()["contract_id"]

    res_cs = client.post(
        f"/api/v1/federation/contracts/{cid}/countersign",
        headers={"X-Initiator-Secret": ORG_A_SECRET, "X-Executor-Secret": ORG_B_SECRET},
    )
    assert res_cs.status_code == 200
    assert res_cs.json()["status"] == "SIGNED"

    res_act = client.post(
        f"/api/v1/federation/contracts/{cid}/activate",
        headers={"X-Initiator-Secret": ORG_A_SECRET, "X-Executor-Secret": ORG_B_SECRET},
    )
    assert res_act.status_code == 200
    assert res_act.json()["status"] == "ACTIVE"


def test_fed18_23_rest_api_mesh_and_lineage_endpoints() -> None:
    client = TestClient(app)
    res_peer = client.post(
        "/api/v1/mesh/peers",
        json={
            "node_id": "api_mesh_node_1",
            "tenant_id": "api_tenant_mesh",
            "endpoint": "https://peer1.example",
            "capabilities": ["inference"],
        },
    )
    assert res_peer.status_code == 200
    assert res_peer.json()["status"] == MeshNodeStatus.HEALTHY

    res_assign = client.post(
        "/api/v1/mesh/tasks",
        json={"task_id": "api_mesh_task_1", "required_capabilities": ["inference"]},
    )
    assert res_assign.status_code == 200
    token = res_assign.json()["fencing_token"]

    res_stale = client.post(
        "/api/v1/mesh/tasks/api_mesh_task_1/commit",
        json={"node_id": "api_mesh_node_1", "fencing_token": token + 99},
    )
    assert res_stale.status_code == 409

    res_commit = client.post(
        "/api/v1/mesh/tasks/api_mesh_task_1/commit",
        json={"node_id": "api_mesh_node_1", "fencing_token": token},
    )
    assert res_commit.status_code == 200

    res_dec = client.post(
        "/api/v1/federation/lineage/decisions",
        json={
            "tenant_id": "api_tenant_a",
            "blinded_label": "audit_step",
            "internal_payload": {"secret": "never-exported"},
        },
    )
    assert res_dec.status_code == 200
    res_exp = client.post(
        "/api/v1/federation/lineage/export",
        headers={"X-Lineage-Secret": ORG_A_SECRET},
    )
    assert res_exp.status_code == 200
    assert "never-exported" not in json.dumps(res_exp.json())


def test_fed18_24_cli_federation_and_mesh_commands(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ATLAS_FEDERATION_SECRET", ORG_A_SECRET)
    monkeypatch.setattr("atlas_cli.commands.federation._negotiator", ContractNegotiator())
    monkeypatch.setattr("atlas_cli.commands.federation._mesh", SelfHealingMesh())

    assert (
        cli_main(
            [
                "federation",
                "contract",
                "propose",
                "--initiator",
                "cli_org_a",
                "--executor",
                "cli_org_b",
                "--task-type",
                "supply_chain_sync",
                "--input-schema",
                '{"order_id":"str"}',
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "Contract proposed:" in out

    assert cli_main(["federation", "contract", "list"]) == 0
    assert "supply_chain_sync" in capsys.readouterr().out

    assert (
        cli_main(
            [
                "mesh",
                "peers",
                "register",
                "cli_node_1",
                "--tenant",
                "cli_org_a",
                "--endpoint",
                "https://cli-node-1.example",
                "--capabilities",
                "gpu,browser",
            ]
        )
        == 0
    )
    assert "Mesh peer registered: cli_node_1" in capsys.readouterr().out

    assert cli_main(["mesh", "peers", "list"]) == 0
    assert "cli_node_1" in capsys.readouterr().out

    assert cli_main(["mesh", "peers", "probe"]) == 0
    assert "Mesh probe complete:" in capsys.readouterr().out


# ── Constitution Rule 3: Zero-Dependency Core ────────────────────────────────


def test_fed18_25_core_zero_external_dependency_invariant() -> None:
    pyproject = Path(__file__).resolve().parents[2] / "packages" / "atlas-core" / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    deps = [d.lower() for d in data["project"]["dependencies"]]
    assert all(d.startswith("pydantic") for d in deps), f"Unexpected core deps: {deps}"
