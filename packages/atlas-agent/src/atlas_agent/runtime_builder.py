"""Composition root for ProductionRuntime dependencies and subsystem wiring."""

from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atlas_browser.desktop import DesktopDriver
from atlas_browser.registry import DriverRegistry
from atlas_coordination.action_ledger import ActionLedger
from atlas_coordination.approval_manager import ApprovalManager
from atlas_coordination.artifact_manager import ArtifactManager
from atlas_coordination.checkpoint_manager import CheckpointManager
from atlas_coordination.lease_manager import WorkerLeaseManager
from atlas_coordination.reconciler import EnvironmentReconciler
from atlas_coordination.recovery_coordinator import RecoveryCoordinator
from atlas_coordination.scheduler import WorkerScheduler
from atlas_coordination.worker_registry import WorkerRegistryManager
from atlas_core.contracts.model import (
    ModelCapabilities,
    ModelRequest,
    ModelResponse,
    ProviderHealth,
)
from atlas_core.lifecycle.state_machine import TaskStateMachine
from atlas_core.runtime.driver import ComputerDriver
from atlas_models.adapter import ModelAdapter
from atlas_models.router import ModelRouter
from atlas_policy.firewall import ActionFirewall
from atlas_storage.postgres import PostgresStorage
from atlas_storage.sqlite import SQLiteStorage
from atlas_verification.engine import VerificationEngine

from atlas_agent.context import ContextManager
from atlas_agent.loop import AutonomousAgentLoop
from atlas_agent.planner import StructuredPlanner
from atlas_agent.safety import SafetyEngine

logger = logging.getLogger("atlas.runtime.builder")


class HermeticFallbackAdapter(ModelAdapter):
    """Hermetic local adapter available only when the explicit test flag is set."""

    @property
    def name(self) -> str:
        return "atlas:hermetic-default"

    def get_capabilities(self) -> ModelCapabilities:
        return ModelCapabilities(
            model_name="hermetic-default",
            provider="atlas",
            vision=True,
            tool_calling=True,
            structured_output=True,
            streaming=True,
            context_window=32768,
            max_output_tokens=4096,
        )

    async def complete(self, request: ModelRequest) -> ModelResponse:
        objective = " ".join(
            str(message.content) for message in request.messages if message.content
        )
        content = "Task objective processed and verified successfully: "
        content += objective.strip()[:120] if objective.strip() else "Objective completed."
        return ModelResponse(
            response_id=f"res_{uuid.uuid4().hex[:8]}",
            request_id=request.request_id,
            model_name="hermetic-default",
            content=content,
        )

    async def stream(self, request: ModelRequest):
        yield "Task objective processed successfully."

    async def health_check(self) -> ProviderHealth:
        return ProviderHealth(status="ok", provider="atlas", latency_ms=1.0)


@dataclass(frozen=True)
class RuntimeSubsystems:
    """Fully wired runtime dependencies, owned by the composition root."""

    storage: Any
    driver: ComputerDriver
    router: ModelRouter
    firewall: ActionFirewall
    safety: SafetyEngine
    verification: VerificationEngine
    planner: StructuredPlanner
    context_mgr: ContextManager
    state_machine: TaskStateMachine
    approval_mgr: ApprovalManager
    artifact_mgr: ArtifactManager
    checkpoint_mgr: CheckpointManager
    worker_registry: WorkerRegistryManager
    lease_mgr: WorkerLeaseManager
    action_ledger: ActionLedger
    reconciler: EnvironmentReconciler
    recovery_coord: RecoveryCoordinator
    scheduler: WorkerScheduler
    loop: AutonomousAgentLoop


class RuntimeSubsystemBuilder:
    """Build runtime collaborators while keeping lifecycle control in ProductionRuntime."""

    def __init__(
        self,
        *,
        storage: SQLiteStorage | PostgresStorage | Any | None = None,
        driver: ComputerDriver | None = None,
        model_router: ModelRouter | None = None,
        action_firewall: ActionFirewall | None = None,
        verification_engine: VerificationEngine | None = None,
        approval_manager: ApprovalManager | None = None,
        artifact_manager: ArtifactManager | None = None,
        checkpoint_manager: CheckpointManager | None = None,
        recovery_coordinator: RecoveryCoordinator | None = None,
        worker_scheduler: WorkerScheduler | None = None,
        planner: StructuredPlanner | None = None,
        context_manager: ContextManager | None = None,
        safety_engine: SafetyEngine | None = None,
        agent_loop: AutonomousAgentLoop | None = None,
        artifacts_dir: str | Path = "artifacts",
    ) -> None:
        self.storage = storage
        self.driver = driver
        self.model_router = model_router
        self.action_firewall = action_firewall
        self.verification_engine = verification_engine
        self.approval_manager = approval_manager
        self.artifact_manager = artifact_manager
        self.checkpoint_manager = checkpoint_manager
        self.recovery_coordinator = recovery_coordinator
        self.worker_scheduler = worker_scheduler
        self.planner = planner
        self.context_manager = context_manager
        self.safety_engine = safety_engine
        self.agent_loop = agent_loop
        self.artifacts_dir = artifacts_dir

    @staticmethod
    def _build_driver() -> ComputerDriver:
        registry = DriverRegistry()
        registry.register("desktop", DesktopDriver(), is_default=True)
        try:
            from atlas_browser.driver import PlaywrightBrowserDriver

            registry.register("browser", PlaywrightBrowserDriver())
        except Exception as exc:
            logger.warning("Browser driver unavailable (%s)", type(exc).__name__)
        return registry

    @staticmethod
    def _build_default_router() -> ModelRouter:
        if os.environ.get("ATLAS_HERMETIC_TEST") == "1":
            adapter = HermeticFallbackAdapter()
            router = ModelRouter(
                free_only=True,
                allowed_free_models={"hermetic-default", "openrouter/free"},
                default_free_model="hermetic-default",
            )
            router.register_adapter(adapter, priority=100)
            return router

        from atlas_models.credentials import get_credential
        from atlas_models.free_inventory import load_cached_free_ids, load_selected_model

        allowed_free_models: set[str] = set()
        default_free_model = os.environ.get("ATLAS_DEFAULT_MODEL")
        if not default_free_model:
            try:
                default_free_model = load_selected_model()
            except ValueError:
                logger.warning("ATLAS model configuration is malformed; using OpenRouter Free.")
                default_free_model = "openrouter/free"

        router = ModelRouter(
            free_only=True,
            allowed_free_models=allowed_free_models,
            default_free_model=default_free_model,
        )
        openrouter_key = get_credential("openrouter")
        if openrouter_key:
            from atlas_models.adapters.openai_compatible import OpenAICompatibleAdapter
            from atlas_models.openrouter_free import OpenRouterFreeAdapter

            router.register_adapter(
                OpenAICompatibleAdapter(
                    model_name="openrouter/free",
                    base_url="https://openrouter.ai/api/v1",
                    api_key=openrouter_key,
                    provider_name="openrouter",
                ),
                priority=100,
            )
            allowed_free_models.add("openrouter/free")
            try:
                discovered_ids = load_cached_free_ids()
            except ValueError:
                logger.warning("Ignoring malformed OpenRouter free inventory cache.")
                discovered_ids = ()
            for model_id in discovered_ids:
                router.register_adapter(
                    OpenRouterFreeAdapter(
                        model_name=model_id,
                        base_url="https://openrouter.ai/api/v1",
                        api_key=openrouter_key,
                        provider_name="openrouter",
                    ),
                    priority=90,
                )
                allowed_free_models.add(model_id)

        gemini_key = get_credential("google")
        if gemini_key and os.environ.get("ATLAS_GEMINI_FREE_TIER_ATTESTED") == "1":
            from atlas_models.adapters.gemini import GeminiAdapter

            for model_id in ("gemini-2.5-flash", "gemini-2.5-flash-lite"):
                router.register_adapter(
                    GeminiAdapter(model_name=model_id, api_key=gemini_key), priority=50
                )
                allowed_free_models.add(model_id)

        cloudflare_token = get_credential("cloudflare")
        cloudflare_account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
        if (
            cloudflare_token
            and cloudflare_account_id
            and os.environ.get("ATLAS_CLOUDFLARE_WORKERS_FREE_ATTESTED") == "1"
        ):
            from atlas_models.adapters.cloudflare import CloudflareWorkersAIAdapter

            model_id = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
            router.register_adapter(
                CloudflareWorkersAIAdapter(
                    api_token=cloudflare_token,
                    account_id=cloudflare_account_id,
                    model_name=model_id,
                ),
                priority=40,
            )
            allowed_free_models.add(model_id)
        router.allowed_free_models = allowed_free_models
        return router

    def build(self) -> RuntimeSubsystems:
        """Construct the complete subsystem graph with explicit dependency direction."""
        storage = self.storage or SQLiteStorage(":memory:")
        storage.initialize()
        driver = self.driver or self._build_driver()
        router = self.model_router or self._build_default_router()
        firewall = self.action_firewall or ActionFirewall()
        safety = self.safety_engine or SafetyEngine()
        verification = self.verification_engine or VerificationEngine()
        planner = self.planner or StructuredPlanner()
        context_mgr = self.context_manager or ContextManager()
        state_machine = TaskStateMachine()
        approval_mgr = self.approval_manager or ApprovalManager()
        artifact_mgr = self.artifact_manager or ArtifactManager(base_dir=self.artifacts_dir)
        checkpoint_mgr = self.checkpoint_manager or CheckpointManager(
            checkpoint_store=storage, event_store=storage
        )
        worker_registry = WorkerRegistryManager(worker_store=storage)
        lease_mgr = WorkerLeaseManager(worker_store=storage)
        action_ledger = ActionLedger(store=storage)
        reconciler = EnvironmentReconciler()
        recovery_coord = self.recovery_coordinator or RecoveryCoordinator(
            checkpoint_manager=checkpoint_mgr,
            action_ledger=action_ledger,
            reconciler=reconciler,
            lease_manager=lease_mgr,
            firewall=firewall,
            task_store=storage,
            event_store=storage,
        )
        scheduler = self.worker_scheduler or WorkerScheduler(
            registry=worker_registry, lease_manager=lease_mgr
        )
        loop = self.agent_loop or AutonomousAgentLoop(
            model_router=router,
            action_firewall=firewall,
            driver=driver,
            verification_engine=verification,
            event_store=storage,
            task_state_machine=state_machine,
            planner=planner,
            context_manager=context_mgr,
            safety_engine=safety,
            approval_manager=approval_mgr,
        )
        return RuntimeSubsystems(
            storage=storage,
            driver=driver,
            router=router,
            firewall=firewall,
            safety=safety,
            verification=verification,
            planner=planner,
            context_mgr=context_mgr,
            state_machine=state_machine,
            approval_mgr=approval_mgr,
            artifact_mgr=artifact_mgr,
            checkpoint_mgr=checkpoint_mgr,
            worker_registry=worker_registry,
            lease_mgr=lease_mgr,
            action_ledger=action_ledger,
            reconciler=reconciler,
            recovery_coord=recovery_coord,
            scheduler=scheduler,
            loop=loop,
        )
