"""HTTP authentication and declarative action policies, separate from domain logic."""

import hmac
import time
from uuid import uuid4

from fastapi import Request
from platform_backend.api.auth.grafana import BROWSER_AUTH, TOKEN, USERINFO
from platform_backend.api.auth.oidc import CLIENTS as OIDC_CLIENTS, PUBLIC_ROUTES as OIDC_ROUTES
from platform_backend.modules.observability.grafana import DATASOURCES
from platform_backend.api.dynamic_config.routers import RUNTIME_PATH
from platform_backend.api.secrets.routers import RUNTIME_SECRET_PATH
from platform_backend.modules.network.egress_service import RUNTIME_ROUTE as EGRESS_ROUTE, RUNTIME_REPORT as EGRESS_REPORT, CONTROLLER_CONFIG as EGRESS_CONFIG, APPLICATION_CONFIG as EGRESS_APP_CONFIG, NODE_OPERATIONS as EGRESS_NODE_OPERATIONS
from fastapi.responses import JSONResponse
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.service import Principal
from platform_backend.modules.vps import repository as vps
from starlette.concurrency import run_in_threadpool
from .route_matching import match_route

PUBLIC = {("POST", "/api/v1/auth/login"), ("POST", "/api/v1/auth/invitations/accept")}
POLICIES = {
    ("GET", "/vps"): "vps.read",
    ("POST", "/vps"): "vps.create",
    ("GET", "/vps/{id}"): "vps.read",
    ("PATCH", "/vps/{id}"): "vps.update",
    ("POST", "/vps/{id}/prepare"): "vps.prepare",
    ("GET", "/vps/{id}/enrollment"): "vps.agent.manage",
    ("POST", "/vps/{id}/enrollment/prepare"): "vps.agent.manage",
    ("POST", "/vps/{id}/enrollment/confirm"): "vps.agent.manage",
    ("POST", "/vps/{id}/enrollment/host-key"): "vps.agent.manage",
    ("GET", "/vps/{id}/agent/control-routes"): "vps.agent.manage",
    ("PUT", "/vps/{id}/agent/control-routes"): "vps.agent.manage",
    ("GET", "/vps/{id}/agent/control-routes/{route}/delivery"): "vps.agent.manage",
    ("POST", "/vps/{id}/agent/control-routes/{route}/deliveries"): "vps.agent.manage",
    ("GET", "/vps/{id}/agent/control-routes/{route}/installers/{node}"): "vps.agent.manage",
    ("POST", "/vps/{id}/observations"): "vps.metrics.read",
    ("GET", "/vps/{id}/metrics"): "vps.metrics.read",
    ("GET", "/vps/{id}/prometheus-metrics"): "vps.metrics.read",
    ("GET", "/vps/{id}/observability/grafana-link"): "vps.metrics.read",
    ("GET", "/vps/{id}/observability/active-alerts"): "vps.metrics.read",
    ("GET", "/metrics"): "vps.metrics.read",
    ("POST", "/vps/{id}/commands"): "vps.command",
    ("GET", "/vps/{id}/commands/{command_id}"): "vps.operations.read",
    ("GET", "/vps/{id}/commands/{command_id}/logs"): "vps.operations.read",
    ("POST", "/vps/{id}/commands/{command_id}/cancel"): "vps.operations.cancel",
    ("POST", "/vps/{id}/services/{name}/actions"): "vps.service-action",
    ("POST", "/vps/{id}/projects/{project_id}/down"): "vps.command",
    ("GET", "/vps/{id}/projects/{project_id}"): "vps.operations.read",
    ("GET", "/vps/{id}/projects"): "vps.operations.read",
    ("GET", "/vps/{id}/project-bindings"): "vps.read",
    ("PUT", "/vps/{id}/project-bindings"): "vps.assign",
    ("GET", "/operations"): "vps.operations.read",
    ("GET", "/operations/{id}"): "vps.operations.read",
    ("GET", "/operations/{id}/steps"): "vps.operations.read",
    ("GET", "/operations/{id}/logs"): "vps.operations.read",
    ("POST", "/operations/{id}/cancel"): "vps.operations.cancel",
    ("POST", "/network/internet/transport-links/{link}/deliveries"): "network.internet.manage",
    ("POST", "/network/internet/transport-links/{link}/withdrawals"): "network.internet.manage",
    ("GET", "/network/internet/transport-deliveries/{ident}"): "network.internet.manage",
    ("POST", "/network/internet/transport-deliveries/{ident}/probes"): "network.internet.manage",
    ("POST", "/network/internet/proxy-keys"): "network.internet.manage",
    ("GET", "/network/internet/configuration"): "network.internet.read",
    ("PUT", "/network/internet/configuration"): "network.internet.manage",
    ("GET", "/network"): "network.read",
    ("POST", "/network/records"): "network.update",
    ("POST", "/terminal-sessions"): "terminal.create",
    ("GET", "/terminal-sessions/{id}"): "terminal.create",
    ("DELETE", "/terminal-sessions/{id}"): "terminal.create",
    ("GET", "/audit-events"): "vps.audit.read",
}
for path in ("connection-checks", "host-key-confirmations"):
    POLICIES[("POST", "/vps/{id}/" + path)] = "vps.connection.update"
POLICIES[("PATCH", "/vps/{id}/connection")] = "vps.connection.update"
for method, path in (("POST", "migration-plans"), ("GET", "migration-plans/{identity}"), ("POST", "migrations"), ("GET", "migrations"), ("GET", "migrations/{identity}"), ("POST", "migrations/{identity}/retry")):
    POLICIES[(method, "/vps/{source}/" + path)] = "vps.migrate"
for path in ("detach-plans", "detach"):
    POLICIES[("POST", "/vps/{id}/" + path)] = "vps.detach"
for path in (
    "configuration",
    "configuration-versions",
    "configuration/status",
    "agent",
    "routes",
):
    POLICIES[("GET", "/vps/{id}/" + path)] = "vps.agent.manage"
POLICIES[("GET", "/vps/{id}/agent")] = "vps.read"
POLICIES[("PUT", "/vps/{id}/configuration")] = "vps.prepare"
for path in ("observations", "observation-history", "audit-events"):
    POLICIES[("GET", "/vps/{id}/" + path)] = "vps.audit.read"
for path in (
    "/agents",
    "/agents/{id}",
    "/agents/{id}/configuration-versions",
    "/agents/{id}/observations",
    "/agents/{id}/audit-events",
):
    POLICIES[("GET", path)] = "vps.agent.manage"
for action in (
    "check",
    "restart",
    "upgrade",
    "rotate-credential",
    "revoke",
    "re-enroll",
):
    POLICIES[("POST", "/vps/{id}/agent/" + action)] = "vps.agent.manage"
IDENTITY_PREFIXES = (
    "/vps/metrics",
    "/grafana/configure",
    "/configurations",
    "/documentation",
    "/traffic",
    "/users",
    OIDC_CLIENTS.removeprefix("/api/v1"),
    "/roles",
    "/permissions",
    "/memberships",
    "/invitations",
    "/identity/audit-events",
    "/observability/zones",
    "/observability/projects",
    "/observability/alert-channels",
    # Catalog services perform project ownership checks; middleware still handles auth/CSRF.
    "/data-placement-plans",
    "/data-infra-jobs",
    "/backup-targets",
    "/backups",
    "/data-grants",
    "/data-clusters",
    "/data-nodes",
    "/data-connections",
    "/data-resources",
    "/data-access-jobs",
    "/data-audit-events",
    "/secrets",
    "/projects",
    "/applications",
    "/application-workflow-capabilities",
    "/project-delivery-activity",
    "/deployments",
    "/environments",
    "/services",
    "/repositories",
    "/repository-syncs",
    "/vpn/audit-events",
    "/me/",
    "/session",
    "/bootstrap",
)
STATUS = {
    "unauthenticated": 401,
    "forbidden": 403,
    "not_found": 404,
    "conflict": 409,
    "revision_mismatch": 412,
    "invalid_input": 422,
    "rate_limited": 429,
    "upstream_unavailable": 502,
    "unavailable": 503,
}


def error_response(exc, *, operation_id=None):
    status = STATUS[exc.code]
    return JSONResponse(
        {
            "error": {
                "code": exc.code.upper(),
                "message": str(exc),
                "fieldErrors": [],
                "retryable": status >= 500,
                "operationId": operation_id,
            }
        },
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


def authenticated(request: Request):
    return request.state.principal


def install_security(app, identity, store, settings, control_token):
    def authorize(request, route_path, parameters):
        if route_path in OIDC_ROUTES:
            return  # These endpoints enforce cookie, client or bearer authentication in their handlers.
        if hasattr(app.state, "grafana"):
            if route_path in BROWSER_AUTH or route_path == TOKEN:
                return  # The OAuth endpoints authenticate the browser or client themselves.
            if route_path == USERINFO or route_path.startswith(DATASOURCES + "/"):
                actor, user = app.state.grafana.oauth.authenticate(
                    request.headers.get("authorization", "")
                )
                request.state.principal = actor
                request.state.grafana_user = user
                return
        if (request.method, route_path) in (("POST", "/api/v1/documentation/sources/{id}/ci-builds"), ("GET", "/api/v1/documentation/sources/{id}/ci-builds/{build_id}")):
            claims = app.state.documentation.authenticate_ci(parameters["id"], request.headers.get("authorization", ""))
            request.state.documentation_ci = claims
            request.state.principal = Principal("github-actions:" + claims["repository_id"], False)
            return
        if (request.method, route_path) in (
            ("POST", EGRESS_ROUTE),
            ("POST", EGRESS_REPORT),
            ("POST", "/api/v1/network/internet/controller/account-states"),
            ("GET", EGRESS_CONFIG),
            ("GET", EGRESS_APP_CONFIG),
            ("GET", "/api/v1/network/internet/application/metrics"),
            ("GET", "/api/v1/network/internet/controller/transports"),
            ("GET", "/api/v1/network/internet/controller/routes"),
            ("GET", "/api/v1/network/internet/controller/wg-forwards"),
            ("POST", "/api/v1/network/internet/controller/wg-forwards/policies"),
            ("POST", "/api/v1/network/internet/controller/wg-forwards/deliveries"),
            ("POST", "/api/v1/network/internet/controller/wg-forwards/nodes/{node}/withdrawals"),
            ("GET", "/api/v1/network/internet/controller/wg-forwards/deliveries/{ident}"),
            ("GET", "/api/v1/network/internet/controller/relays"),
            ("POST", "/api/v1/network/internet/controller/relays/deliveries"),
            ("POST", "/api/v1/network/internet/controller/relays/components/{component}/withdrawals"),
            ("GET", "/api/v1/network/internet/controller/relays/deliveries/{ident}"),
            ("POST", "/api/v1/network/internet/controller/relays/deliveries/{ident}/probes"),
            ("POST", "/api/v1/network/internet/controller/transports/links/{link}/deliveries"),
            ("POST", "/api/v1/network/internet/controller/transports/links/{link}/withdrawals"),
            ("GET", "/api/v1/network/internet/controller/transports/deliveries/{ident}"),
            ("POST", "/api/v1/network/internet/controller/transports/deliveries/{ident}/probes"),
            ("POST", "/api/v1/network/internet/wg-session-operations"),
            ("GET", "/api/v1/network/internet/wg-session-operations/{identity}"),
            ("POST", EGRESS_NODE_OPERATIONS),
            ("GET", EGRESS_NODE_OPERATIONS + "/{identity}"),
            ("POST", "/api/v1/observability/workload-token"),
            ("GET", RUNTIME_SECRET_PATH),
            ("HEAD", RUNTIME_SECRET_PATH),
        ):
            record = app.state.observability_workloads.authenticate(
                request.headers.get("authorization", "")
            )
            request.state.observability_workload = record
            request.state.principal = Principal("workload:" + record["id"], False)
            return
        authorization = request.headers.get("authorization", "")
        if authorization:
            supplied = authorization.removeprefix("Bearer ")
            if (
                not control_token
                or not authorization.startswith("Bearer ")
                or not hmac.compare_digest(supplied, control_token)
            ):
                raise DomainError("unauthenticated", "Invalid control token")
            principal = Principal("service:control", True)
        else:
            cookie = request.cookies.get("platform_session", "")
            if route_path in ('/api/v1/session', '/api/v1/bootstrap'):
                principal, request.state.session_view = identity.sessions.bootstrap(cookie)
            else:
                principal = identity.sessions.authenticate(cookie)
            request.state.principal = principal
            if request.method not in (
                "GET",
                "HEAD",
                "OPTIONS",
            ) and not hmac.compare_digest(
                request.headers.get("x-csrf-token", ""), principal.csrf or ""
            ):
                raise DomainError("forbidden", "CSRF token required")
        request.state.principal = principal
        device_id = request.headers.get("x-platform-device-id")
        if device_id:
            app.state.network_access.authorize(
                principal, device_id, request.client.host if request.client else ""
            )
        path = route_path.removeprefix("/api/v1")
        if any(
            path == prefix or path.startswith(prefix + "/")
            for prefix in IDENTITY_PREFIXES
            if not prefix.endswith("/")
        ) or path.startswith("/me/"):
            return
        permission = POLICIES.get((request.method, path))
        if permission is None:
            raise DomainError("forbidden", "Route has no authorization policy")
        host_id = (
            parameters.get("id")
            if path.startswith("/vps/{id}")
            else request.query_params.get("targetId")
            if path == "/metrics"
            else None
        )
        projects = (
            vps.host_project_ids(store, host_id)
            if host_id
            else tuple(
                project for scope, project, _ in principal.grants if scope == "project"
            )
            if path == "/vps"
            else ()
        )
        if host_id:
            principal.require("vps.read", projects)
        principal.require(permission, projects)

    @app.middleware("http")
    async def security(request, call_next):
        if not request.url.path.startswith("/api/v1"):
            return await call_next(request)
        route_path = "unmatched"
        parameters = {}
        resolved = match_route(app.routes, request.scope)
        if resolved is not None:
            route_path, parameters = resolved
        request.scope["platform.metric_route"] = route_path
        if request.method == "GET" and route_path == RUNTIME_PATH:
            # The runtime handler authenticates a dedicated credential on every poll.
            # Successful polls do not create user-session audit rows.
            response = await call_next(request)
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response
        audit_id = "request_" + uuid4().hex
        journal = app.state.network_access.repository
        status = 500
        response = None
        timings = {}
        operation_id = parameters.get("command_id")
        if route_path.startswith("/api/v1/operations/{id}"):
            operation_id = parameters.get("id")
        try:
            denial = None
            started = time.perf_counter()
            try:
                origin = request.headers.get("origin")
                if (
                    request.method not in ("GET", "HEAD", "OPTIONS")
                    and origin
                    and origin not in settings.origins
                ):
                    raise DomainError("forbidden", "Origin is not allowed")
                if (request.method, request.url.path) in PUBLIC:
                    if (
                        request.headers.get("content-type", "").split(";")[0]
                        != "application/json"
                    ):
                        raise DomainError("invalid_input", "JSON body is required")
                elif route_path != "unmatched":
                    await run_in_threadpool(authorize, request, route_path, parameters)
            except DomainError as exc:
                denial = exc
            finally:
                timings['auth'] = (time.perf_counter() - started) * 1000
            principal = getattr(request.state, "principal", None)
            started = time.perf_counter()
            await run_in_threadpool(
                journal.journal,
                id=audit_id,
                actor_user_id=principal.user_id if principal else None,
                device_id=(request.headers.get("x-platform-device-id") or "")[:100]
                or None,
                source_ip=request.client.host if request.client else None,
                method=request.method,
                route=route_path,
                target_id=str(parameters.get("id", ""))[:200] or None,
                created_at=time.time(),
                status=None,
                finished_at=None,
                operation_id=operation_id,
            )
            timings['audit_start'] = (time.perf_counter() - started) * 1000
            started = time.perf_counter()
            response = error_response(denial) if denial else await call_next(request)
            # call_next returns once response headers exist. Streaming/SSE body
            # duration is deliberately excluded from this latency measurement.
            timings['handler_headers'] = (time.perf_counter() - started) * 1000
            status = response.status_code
            operation_id = (
                response.headers.get("x-platform-operation-id") or operation_id
            )
            response.headers["X-Request-Id"] = audit_id
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response
        finally:
            started = time.perf_counter()
            await run_in_threadpool(
                journal.finish, audit_id, status, time.time(), operation_id
            )
            timings['audit_finish'] = (time.perf_counter() - started) * 1000
            if response is not None:
                response.headers['Server-Timing'] = ', '.join(
                    name + ';dur=' + format(duration, '.2f')
                    for name, duration in timings.items()
                )
