"""Production API composition. Run uvicorn platform_backend.app:create_app --factory."""

from .infrastructure.vps.control import AgentControlRoutes

from contextlib import asynccontextmanager
from fastapi import FastAPI
from agent.src.infrastructure.tracing import TraceMiddleware
from .infrastructure.tracing import create_tracing
from .settings import Settings
from .infrastructure.cache import create_cache, identity_snapshot_sealer
from .common.cache import NullCache
from .infrastructure.vps.client import agent_connection_scope
from .infrastructure.vps.endpoints import AgentEndpointResolver, resolver_scope
from .modules.vps.repository import agent_relay_credentials
from .modules.vps.repository import Store
from .modules.identity.repository import IdentityRepository
from .modules.identity.service import IdentityService
from .api.common.security import install_security, authenticated
from .api.common.errors import install_domain_errors
from .api.vps import routers
from .api.auth.routers import create_router as auth_router
from .api.users.routers import create_router as users_router
from .api.projects.routers import create_router as projects_router
from .modules.projects.repository import ProjectRepository
from .modules.projects.service import ProjectService
from .infrastructure.github import normalize_url
from .modules.secrets.repository import SecretRepository
from .modules.secrets.service import SecretService
from .infrastructure.secret_storage import EncryptedSecretStorage
from .api.secrets.routers import create_router as secrets_router
from .api.secrets.routers import create_runtime_router as runtime_secrets_router
from .api.dynamic_config.routers import create_router as config_router, create_runtime_router
from .modules.dynamic_config.repository import ConfigRepository
from .modules.dynamic_config.service import ConfigService
from .api.observability.routers import create_router as observability_router
from .modules.observability.repository import ZoneRepository
from .modules.observability.service import ZoneService, WorkloadService


def create_app(
    store=None,
    token=None,
    *,
    settings=None,
    agent_connection_factory=None,
    host_key_inspector=None,
    invitation_delivery=None,
    observability_client_factory=None,
    documentation_provider=None, documentation_storage=None, documentation_oidc=None,
    tracing=None,
    alert_telegram_bot=None,
):
    settings = settings or (store.config if store is not None else Settings.load())
    database = store or Store(config=settings)
    if tracing is None:
        tracing = create_tracing(database, "platform-api")
    cache = create_cache(settings)
    security_cache = None
    if not isinstance(cache, NullCache):
        from .modules.identity.security_cache import IdentitySnapshotCache
        security_cache = IdentitySnapshotCache(
            cache, identity_snapshot_sealer(settings.encryption_key),
            namespace=settings.public_url,
        )
    identity = IdentityService(
        IdentityRepository(database.engine), settings, invitation_delivery,
        security_cache=security_cache,
    )
    resolver = AgentEndpointResolver(
        lambda url: agent_relay_credentials(database, url),
        enabled=settings.ssh_fallback,
        control_lookup=AgentControlRoutes(database),
    )

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            cache.close()
            if tracing:
                tracing.close()
            resolver.close()
            app.state.delivery.source.provider.close()
            if documentation_provider is None:
                docs_provider.close()
            if store is None:
                database.engine.dispose()

    app = FastAPI(title="Platform API", version="0.4.0", lifespan=lifespan)
    app.state.identity, app.state.config = identity, settings
    app.state.cache = cache
    app.state.agent_resolver = resolver
    routers.install(
        app,
        store=database,
        token=token or settings.control_token,
        auth_dependency=authenticated,
        host_key_inspector=host_key_inspector,
    )
    app.router.routes.extend(auth_router(identity, settings).routes)
    app.router.routes.extend(users_router(identity).routes)
    projects = ProjectService(
        ProjectRepository(database.engine),
        {"github": normalize_url},
        settings.project_sync_seconds,
    )
    app.state.projects = projects
    app.state.dynamic_config = ConfigService(ConfigRepository(database.engine), projects.repository)
    app.router.routes.extend(config_router(app.state.dynamic_config).routes)
    app.router.routes.extend(create_runtime_router(app.state.dynamic_config).routes)
    app.router.routes.extend(projects_router(projects).routes)
    observability = ZoneService(
        ZoneRepository(database), projects.repository, database.host,
        database.get_job, database.decrypt,
    )
    app.state.observability_workloads = WorkloadService(observability)
    from .api.observability.alerts import create_router as alerts_router
    from .infrastructure.telegram_alerts import TelegramBot
    from .modules.observability.alert_repository import AlertRepository
    from .modules.observability.alerts import AlertService

    app.state.alerts = AlertService(
        AlertRepository(database.engine), observability, database,
        alert_telegram_bot or TelegramBot(),
    )
    app.router.routes.extend(alerts_router(app.state.alerts).routes)
    app.router.routes.extend(
        observability_router(
            observability, query_client_factory=observability_client_factory
        ).routes
    )
    if settings.grafana_url:
        from .api.auth.grafana import create_router as grafana_router
        from .modules.identity.grafana import GrafanaOAuth
        from .modules.observability.grafana import Grafana
        from .modules.observability.service import ProjectQueries

        oauth = GrafanaOAuth(identity, settings.grafana_url, settings.encryption_key)
        app.state.grafana = Grafana(
            observability, oauth, settings.public_url,
            settings.grafana_url, settings.grafana_zone_name,
            metrics_sidecar_zones=frozenset(zone for zone, _, _ in settings.observability_metrics_sidecars),
            available_metrics_scopes=settings.grafana_available_metrics_scopes,
        )
        app.router.routes.extend(grafana_router(
            app.state.grafana, identity, ProjectQueries(
                observability, observability_client_factory, metrics_sidecars=settings.observability_metrics_sidecars,
            )
        ).routes)
    secrets = SecretService(
        SecretRepository(database.engine),
        ProjectRepository(database.engine),
        EncryptedSecretStorage(settings, database.cipher),
        encrypt=database.encrypt, decrypt=database.decrypt,
    )
    app.state.secrets = secrets
    app.router.routes.extend(secrets_router(secrets).routes)
    app.router.routes.extend(runtime_secrets_router(secrets).routes)
    from .api.auth.oidc import create_router as oidc_router
    from .modules.identity.oidc import ApplicationOIDC

    app.router.routes.extend(oidc_router(
        ApplicationOIDC(database, identity, secrets, settings.public_url),
        settings.public_url,
    ).routes)
    from .modules.data.repository import DataRepository
    from .modules.data.service import DataService
    from .api.data.routers import create_router as data_router
    data = DataService(DataRepository(database.engine), database.encrypt, database.decrypt, secrets.authorize_reference)
    from .api.data.native import create_native_router
    from .api.data.infrastructure import create_infrastructure_router
    from .modules.data.repository import infrastructure_repository
    from .modules.data.service import InfrastructureService
    infrastructure=InfrastructureService(infrastructure_repository(database.engine),data,database)
    app.state.data_infrastructure=infrastructure
    app.router.routes.extend(create_native_router(data).routes)
    app.router.routes.extend(create_infrastructure_router(infrastructure).routes)
    from .infrastructure.data.transfers import TransferProxy
    app.state.data_transfer_proxy=TransferProxy(data,settings.data_allowed_networks)
    app.state.data = data
    app.router.routes.extend(data_router(data).routes)
    from .modules.network.repository import NetworkRepository
    from .modules.network.service import NetworkService
    from .api.network.routers import create_router as network_router
    network = NetworkService(NetworkRepository(database.engine), identity.repository, settings, database.encrypt, database.decrypt)
    app.state.network_access = network
    app.router.routes.extend(network_router(network).routes)
    from .modules.network.egress_repository import EgressRepository
    from .modules.network.egress_service import InternetEgressService
    from .api.network.egress import create_router as internet_router

    app.state.internet_egress = InternetEgressService(
        EgressRepository(database.engine), projects.repository, database,
        secrets, app.state.observability_workloads,
    )
    app.router.routes.extend(internet_router(app.state.internet_egress).routes)
    from .modules.traffic.repository import TrafficRepository
    from .modules.traffic.service import TrafficService
    from .api.traffic.routers import create_router as traffic_router
    app.state.traffic = TrafficService(TrafficRepository(database), projects.repository)
    app.router.routes.extend(traffic_router(app.state.traffic).routes)
    from .modules.documentation.repository import DocumentationRepository
    from .modules.documentation.service import DocumentationService
    from .infrastructure.documentation import DocumentationGitHub, DocumentationS3
    from .infrastructure.github_oidc import GitHubActionsIdentity
    from .api.documentation.routers import create_router as documentation_router
    docs_provider = documentation_provider or DocumentationGitHub(settings)
    app.state.documentation = DocumentationService(DocumentationRepository(database.engine), projects.repository,
        docs_provider, documentation_storage or DocumentationS3(settings), documentation_oidc or GitHubActionsIdentity(settings.public_url))
    app.router.routes.extend(documentation_router(app.state.documentation).routes)
    from .api.deployments.routers import create_router as delivery_router
    from .infrastructure.delivery.composition import service as delivery_service

    app.state.delivery = delivery_service(
        database, projects, data, infrastructure, secrets, app.state.dynamic_config,
        app.state.observability_workloads, app.state.traffic,
    )
    app.router.routes.extend(delivery_router(app.state.delivery).routes)
    from .modules.vps.migration_providers import MigrationProviders
    from .modules.vps.migrations import Migrations
    from .api.vps.migrations import install as install_migrations

    app.state.vps_migrations = Migrations(database, MigrationProviders(app, database))
    install_migrations(app, app.state.vps_migrations, authenticated)
    if settings.public_s3_host:
        from .api.data.public_s3 import install as install_public_objects
        from .infrastructure.data.public_s3 import PublicObjects
        from .modules.identity.permissions import Principal

        reader = Principal("service:public-objects", True)
        install_public_objects(
            app, PublicObjects(data.repository, lambda ref: secrets.reveal(reader, ref)["value"],
                               settings.data_allowed_networks),
            settings.public_s3_host,
        )
    install_domain_errors(app)
    install_security(app, identity, database, settings, token or settings.control_token)

    @app.middleware("http")
    async def relay_context(request, call_next):
        with resolver_scope(resolver), agent_connection_scope(agent_connection_factory):
            return await call_next(request)

    from .api.common.telemetry_metrics import install_metrics
    app.state.http_metrics = install_metrics(app, database)
    if tracing:
        app.add_middleware(TraceMiddleware, runtime=tracing)
    return app
