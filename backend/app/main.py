import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from redis.asyncio import Redis
from sqlalchemy import text

import app.tenancy.entities  # noqa: F401  registers lifecycle/metric ORM tables
from app.agents.market import router as market_router
from app.agents.router import router as agents_router
from app.analysis.connectors import BusinessConnectorService
from app.analysis.datasources import DatasourceService
from app.analysis.reviews import QueryReviewService
from app.analysis.router import analysis_router, reviews_router
from app.analysis.router import router as datasources_router
from app.analysis.semantic import SemanticModelService
from app.analysis.service import AnalysisService
from app.api.errors import (
    RequestTraceMiddleware,
    fail,
    install_error_handlers,
    ok,
)
from app.api.openai import router as openai_router
from app.auth.credentials import CredentialService
from app.auth.departments import ext_router as department_ext_router
from app.auth.departments import router as departments_router
from app.auth.ratelimit import RateLimiter
from app.auth.router import router as auth_router
from app.auth.signup_router import router as signup_router
from app.auth.turnstile import TurnstileVerifier
from app.billing.instrumentation_guard import assert_instrumentation
from app.billing.limiter import RedisLeaseStore, configure_lease_store
from app.billing.metering import configure_metering, reset_metering
from app.billing.providers import configure_billing_provider, reset_billing_provider
from app.billing.router import router as billing_router
from app.connectors.router import router as connectors_router
from app.db import Database
from app.files.factory import create_storage
from app.files.router import router as files_router
from app.files.service import FileService
from app.governance.alerts import COST_ALERT_JOB_KIND, CostAlertEvaluateJobHandler
from app.governance.cleanup import RETENTION_JOB_KIND, RetentionCleanupJobHandler
from app.governance.content import ContentSafetyService
from app.governance.router import router as governance_router
from app.jobs.dispatch import JobDispatcher
from app.jobs.worker import register_heavy_handlers
from app.knowledge.router import aigc_router as knowledge_aigc_router
from app.knowledge.router import core_router as knowledge_core_router
from app.logging import configure_logging
from app.mailer import create_mailer
from app.mcp.router import router as mcp_router
from app.mcp.service import McpService
from app.media.router import router as media_router
from app.media.service import MediaService
from app.memory.cleanup import CLEANUP_JOB_KIND, MemoryCleanupJobHandler
from app.memory.embedding import EMBED_JOB_KIND, MemoryEmbedJobHandler
from app.memory.extraction import EXTRACT_JOB_KIND, MemoryExtractJobHandler
from app.memory.router import router as memory_router
from app.models.router import router as models_router
from app.observability.logging_context import (
    AccessLogMiddleware,
    install_logging_context,
)
from app.observability.router import explore_router
from app.observability.router import router as monitor_router
from app.prompts.router import router as prompts_router
from app.runtime.router import router as runtime_router
from app.runtime.service import RunService, interrupt_stale_runs
from app.sandbox.router import router as sandbox_router
from app.sandbox.service import SandboxService
from app.settings import Settings
from app.skills.router import router as skills_router
from app.tenancy.context import reset_context
from app.tenancy.purge import PURGE_JOB_KIND, PurgeJobHandler
from app.tenancy.router import router as tenancy_router
from app.tenancy.setup import install_tenancy
from app.workflows.execution import JOB_KIND as RUN_JOB_KIND
from app.workflows.execution import RunExecuteHandler, WorkflowRunService
from app.workflows.router import router as workflows_router
from app.workspace.router import router as workspace_router
from app.workspace.service import WorkspaceService

logger = logging.getLogger(__name__)


async def check_database(database: Database, timeout: float) -> bool:
    try:
        async with asyncio.timeout(timeout):
            async with database.engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def check_redis(redis: Redis, timeout: float) -> bool:
    try:
        async with asyncio.timeout(timeout):
            return bool(await redis.ping())
    except Exception:
        return False


def create_app(settings: Settings) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configure_logging(settings.log_level)
        database = Database(settings)
        redis = Redis.from_url(
            settings.redis_url,
            socket_connect_timeout=settings.health_timeout_seconds,
            socket_timeout=settings.health_timeout_seconds,
        )
        app.state.database = database
        app.state.redis = redis
        # Self-service signup dependencies are injectable so tests can substitute a
        # FakeRedis / ``httpx.MockTransport`` / inspect ``LogMailer.outbox``.
        app.state.mailer = create_mailer(settings)
        app.state.turnstile = TurnstileVerifier(settings)
        app.state.rate_limiter = RateLimiter(redis)
        # Billing Wave 3: one metering writer and a cross-instance admission store.
        # The lease store is only installed when Redis answers at startup; without it
        # the runtime and job dispatcher use their in-process bounds, so an absent or
        # unreachable Redis never stalls a run on a connection timeout.
        configure_metering(database)
        # Billing Wave 4: the provider is fail-closed unless a deployment explicitly
        # selects the deterministic fake and sets a webhook secret. Exposed on app.state
        # so the webhook route can verify deliveries without reaching for globals.
        app.state.billing_provider = configure_billing_provider(settings)
        if await check_redis(redis, settings.health_timeout_seconds):
            configure_lease_store(RedisLeaseStore(redis))
        else:
            logger.warning('redis unavailable; distributed admission disabled')
        app.state.run_service = RunService(settings, database)
        app.state.workflow_runs = WorkflowRunService(
            settings, database, app.state.run_service,
        )
        app.state.skill_service = app.state.run_service.skills
        app.state.connector_service = app.state.run_service.connectors
        app.state.datasource_service = DatasourceService(settings)
        app.state.semantic_service = SemanticModelService()
        app.state.query_review_service = QueryReviewService(settings)
        app.state.business_connector_service = BusinessConnectorService(settings)
        app.state.analysis_service = AnalysisService(
            settings, app.state.datasource_service,
            database=database, reviews=app.state.query_review_service,
            semantics=app.state.semantic_service,
        )
        app.state.mcp_service = McpService(credentials=CredentialService(settings))
        content = ContentSafetyService(settings, database)
        app.state.workspace_service = WorkspaceService(
            settings, app.state.file_service, content,
        )
        app.state.sandbox_service = SandboxService(
            settings, database, app.state.file_service, app.state.workspace_service,
        )
        app.state.media_service = MediaService(
            settings, database, app.state.file_service, content,
        )
        app.state.job_dispatcher = JobDispatcher(settings, database)
        dispatcher = app.state.job_dispatcher
        register_heavy_handlers(
            dispatcher, settings, database,
            files=app.state.file_service,
            media=app.state.media_service,
            sandbox=app.state.sandbox_service,
        )
        dispatcher.registry.register(
            RUN_JOB_KIND, RunExecuteHandler(app.state.workflow_runs),
        )
        dispatcher.registry.register(
            EXTRACT_JOB_KIND, MemoryExtractJobHandler(settings, database),
        )
        dispatcher.registry.register(
            EMBED_JOB_KIND,
            MemoryEmbedJobHandler(
                settings, database,
                client_factory=lambda: dispatcher.client_factory(),
            ),
        )
        dispatcher.registry.register(
            CLEANUP_JOB_KIND, MemoryCleanupJobHandler(settings, database),
        )
        dispatcher.registry.register(
            COST_ALERT_JOB_KIND, CostAlertEvaluateJobHandler(settings, database),
        )
        dispatcher.registry.register(
            RETENTION_JOB_KIND, RetentionCleanupJobHandler(settings, database),
        )
        dispatcher.registry.register(
            PURGE_JOB_KIND, PurgeJobHandler(settings, database),
        )
        try:
            await interrupt_stale_runs(database)
        except Exception:
            # The schema may not exist yet (fresh test database); migrations own it.
            logger.warning('stale run interruption skipped: schema not ready')

        # Tenant isolation startup
        install_tenancy()
        install_logging_context()
        logger.info('Tenant registry and filter installed (enforcement mode)')
        assert_instrumentation()

        try:
            yield
        finally:
            # Do not leave a stale service pointing at a disposed engine for the next
            # app (tests build several in one process).
            reset_metering()
            reset_billing_provider()
            configure_lease_store(None)
            await app.state.job_dispatcher.drain()
            # CD-02: release the shared LangGraph checkpoint connection pool before the
            # database engine is disposed so no pooled Postgres connection outlives the app.
            await app.state.workflow_runs.aclose()
            await redis.aclose()
            await database.close()

    app = FastAPI(title="LangNexa Python", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.file_service = FileService(settings, create_storage(settings))

    # Tenant-aware middleware (set/reset tenant context)
    class TenantContextMiddleware:
        """Pure ASGI middleware that sets tenant context for the request."""
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] != "http":
                await self.app(scope, receive, send)
                return

            # The tenant context will be set later by the authentication dependency.
            # We only ensure cleanup.
            try:
                await self.app(scope, receive, send)
            finally:
                reset_context()

    app.add_middleware(AccessLogMiddleware)
    app.add_middleware(TenantContextMiddleware)
    app.add_middleware(RequestTraceMiddleware)
    install_error_handlers(app)
    for router in (
        auth_router, signup_router, department_ext_router, departments_router,
        files_router, workspace_router, sandbox_router, media_router,
        models_router, agents_router, runtime_router, openai_router,
        skills_router, connectors_router, mcp_router, knowledge_aigc_router,
        knowledge_core_router, memory_router, governance_router, datasources_router,
        analysis_router, reviews_router, market_router, prompts_router,
        workflows_router, monitor_router, explore_router, billing_router,
        tenancy_router,
    ):
        app.include_router(router)

    @app.get("/health/live")
    async def live():
        return ok({"status": "live"})

    @app.get("/health/ready")
    async def ready(request: Request):
        database_ready, redis_ready = await asyncio.gather(
            check_database(request.app.state.database, settings.health_timeout_seconds),
            check_redis(request.app.state.redis, settings.health_timeout_seconds),
        )
        if not (database_ready and redis_ready):
            return fail("SERVICE_NOT_READY", "数据库或 Redis 尚未就绪", 503)
        return ok({"status": "ready", "database": "up", "redis": "up"})

    return app


app = create_app(Settings())
