"""Named MCP tools for deployment through the authenticated Platform API."""

from contextlib import closing
from functools import partial
from pathlib import Path
from shlex import quote
from typing import Annotated, Any, Literal
from urllib.parse import urlencode
from uuid import uuid4

import anyio
import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .client import APIError, Client, ClientError, load, validate_url

Record = dict[str, Any]
Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
Revision = Annotated[int, Field(ge=0)]
Environments = Annotated[
    list[Literal["prod", "test"]], Field(min_length=1, max_length=2)
]
Hosts = Annotated[list[Id], Field(min_length=1, max_length=32)]
RequestKey = Annotated[
    str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
]
Availability = Literal[
    "vps", "clusters", "s3_buckets", "observability_zones", "ingress_pools"
]
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
ADD = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
CHANGE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)


def operation_view(operation):
    """Expose explicit diagnostics, never execution requests or arbitrary results."""
    value = {
        key: operation[key]
        for key in (
            "id",
            "applicationId",
            "environmentId",
            "kind",
            "status",
            "createdAt",
            "startedAt",
            "finishedAt",
            "error",
        )
        if key in operation
    }
    value["steps"] = [
        {
            key: step[key]
            for key in (
                "name",
                "status",
                "startedAt",
                "finishedAt",
                "stepId",
                "error",
                "exitCode",
                "log",
            )
            if key in step
        }
        for step in operation.get("steps", [])
    ]
    result = operation.get("result")
    value["result"] = (
        {
            key: result[key]
            for key in (
                "releaseId",
                "snapshotId",
                "undeployedDeploymentId",
                "dataRetained",
                "finishedAt",
            )
            if key in result
        }
        if result
        else None
    )
    # Preserve the existing narrow runtime-removal proof used by MCP lifecycle.
    proof = next(
        (
            step.get("result")
            for step in reversed(operation.get("steps", []))
            if step["name"] == "verify-runtime-removal"
            and step["status"] == "succeeded"
        ),
        None,
    )
    if proof:
        value["runtimeRemovalProof"] = proof
    return value


def create_server(credentials: Path) -> FastMCP:
    mcp = FastMCP(
        "Platform",
        instructions=(
            "Manage applications through the signed-in Platform account. Find existing resources "
            "before creating new ones. Deployment settings use IDs from list_deployment_targets. "
            "Inspect the deployment plan, including errors, before applying it. "
            "Verify the final status with get_delivery_operation."
        ),
    )
    login = f"platform --config-dir {quote(str(credentials.parent))} login --url <Platform HTTPS URL>"

    def request(method, path, body, headers):
        try:
            state = load(credentials)
            state["url"] = validate_url(state["url"])
            if not state.get("session") or not state.get("csrf"):
                raise ValueError("Missing session")
        except (ClientError, KeyError, TypeError, OSError, ValueError):
            raise ToolError(
                f"Load a Platform CLI session first. Run: {login}"
            ) from None
        try:
            with closing(Client(state)) as client:
                if method == "GRAFANA_PREPARE":
                    return client.prepare_grafana()
                return client.request(method, path, body, vpn=False, headers=headers)
        except APIError as exc:
            if exc.status_code == 401:
                raise ToolError(
                    f"Platform session expired or was revoked. Run: {login}"
                ) from None
            raise ToolError(str(exc)) from None
        except httpx.HTTPError:
            raise ToolError(
                "Platform API could not be reached. Check the outcome before retrying a write."
            ) from None

    async def call(method, path, body=None, *, headers=None):
        return await anyio.to_thread.run_sync(
            partial(request, method, path, body, headers)
        )

    @mcp.tool(annotations=READ)
    async def whoami() -> Record:
        """Verify the current session. Returns account identity and platform role."""
        user = (await call("GET", "/session"))["user"]
        return {key: user[key] for key in ("id", "login", "name", "platformRole")}

    @mcp.tool(annotations=READ)
    async def list_projects() -> list[Record]:
        """List projects accessible to this account, with IDs and slugs."""
        return await call("GET", "/projects")

    @mcp.tool(annotations=ADD)
    async def create_project(
        name: str, slug: Id | None = None, description: str = ""
    ) -> Record:
        """Create a project. Check list_projects first to reuse an existing project."""
        return await call(
            "POST",
            "/projects",
            {"name": name, "slug": slug, "description": description},
        )

    @mcp.tool(annotations=READ)
    async def list_applications(project_id: Id) -> list[Record]:
        """List applications and their repository IDs in a project."""
        return await call("GET", f"/projects/{project_id}/applications")

    @mcp.tool(annotations=ADD)
    async def register_application(
        project_id: Id,
        name: str,
        repository_url: str,
        ref: str | None = None,
        environments: Environments | None = None,
    ) -> Record:
        """Add a GitHub repository as an application and queue discovery. Defaults to prod."""
        return await call(
            "POST",
            f"/projects/{project_id}/applications",
            {
                "name": name,
                "repository": {"provider": "github", "url": repository_url, "ref": ref},
                "environments": ["prod"] if environments is None else environments,
            },
        )

    @mcp.tool(annotations=READ)
    async def inspect_application(application_id: Id) -> Record:
        """Read the application, its repository, environments and discovered services."""
        path = f"/applications/{application_id}"
        app = await call("GET", path)
        return {
            "application": app,
            "repository": await call("GET", f"/repositories/{app['repositoryId']}"),
            "environments": await call("GET", path + "/environments"),
            "services": await call("GET", path + "/services"),
        }

    @mcp.tool(annotations=ADD)
    async def sync_repository(repository_id: Id, force: bool = False) -> Record:
        """Queue a repository scan and return its job ID. Force bypasses the commit cache."""
        return await call(
            "POST", f"/repositories/{repository_id}/sync", {"force": force}
        )

    @mcp.tool(annotations=READ)
    async def get_repository_sync(sync_id: Id) -> Record:
        """Read the status and result of a repository scan."""
        return await call("GET", f"/repository-syncs/{sync_id}")

    @mcp.tool(annotations=READ)
    async def list_deployment_targets(
        kind: Availability, cursor: Id | None = None
    ) -> Record:
        """List VPS, data clusters, S3 buckets, observability zones or ingress pools. Cursor is for VPS pages."""
        path = {
            "vps": "/vps",
            "clusters": "/data-clusters",
            "s3_buckets": "/data-resources",
            "observability_zones": "/observability/zones",
            "ingress_pools": "/traffic/pools",
        }[kind]
        if cursor:
            if kind != "vps":
                raise ToolError("Cursor is supported only for VPS")
            path += "?" + urlencode({"cursor": cursor})
        result = await call("GET", path)
        if kind == "vps":
            hosts = result["entities"]["vps"]
            return {
                "items": [hosts[ref["id"]] for ref in result["data"]],
                "nextCursor": result["page"]["nextCursor"],
            }
        if kind == "s3_buckets":
            result = [
                row
                for row in result
                if row["kind"] == "s3-bucket" and row["status"] != "archived"
            ]
        return {"items": result}

    @mcp.tool(annotations=READ)
    async def list_secrets() -> list[Record]:
        """List secret IDs, names and availability rules. Results contain metadata only."""
        return await call("GET", "/secrets")

    @mcp.tool(annotations=ADD)
    async def bind_secret(
        secret_id: Id,
        project_id: Id,
        application_id: Id | None = None,
        environment_id: Id | None = None,
        service_id: Id | None = None,
    ) -> Record:
        """Add one availability rule to a secret, preserving and checking the revision of current rules."""
        if (environment_id or service_id) and not application_id:
            raise ToolError(
                "An application is required when binding an environment or service"
            )
        path = f"/secrets/{secret_id}"
        current = await call("GET", path)
        permissions = (await call("GET", "/session"))["session"]["permissions"]
        if "*" not in permissions and "secret.read" not in permissions:
            raise ToolError(
                "Platform-wide secret.read is required to preserve all existing bindings"
            )
        rule = {
            "projectId": project_id,
            "applicationId": application_id,
            "environmentId": environment_id,
            "serviceId": service_id,
        }
        if any(
            all(old.get(key) == value for key, value in rule.items())
            for old in current["bindings"]
        ):
            return current
        return await call(
            "PATCH",
            path,
            {"bindings": [*current["bindings"], rule]},
            headers={"If-Match": str(current["revision"])},
        )

    @mcp.tool(annotations=READ)
    async def list_oidc_clients() -> list[Record]:
        """List OIDC clients and exact callback URLs. Administrator access is required."""
        return await call("GET", "/oidc/clients")

    @mcp.tool(annotations=ADD)
    async def register_oidc_client(
        client_id: Id, redirect_uri: str, admins_only: bool
    ) -> Record:
        """Register an OIDC client. Choose its login policy and supply the exact HTTPS callback. Platform saves the generated credential in the vault."""
        created = await call(
            "POST",
            "/oidc/clients",
            {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "admins_only": admins_only,
            },
        )
        return {
            "client_id": created["id"],
            "redirect_uri": created["redirect_uri"],
            "admins_only": created["admins_only"],
            "secret_id": created["secret_id"],
        }

    @mcp.tool(annotations=CHANGE)
    async def set_bucket_public_read(bucket_id: Id, enabled: bool) -> Record:
        """Toggle anonymous reading for the whole S3 bucket. Returns the bucket name and readConnectionId for its public URL."""
        path = f"/data-resources/{bucket_id}"
        bucket = await call("GET", path)
        if bucket["kind"] != "s3-bucket" or bucket["status"] == "archived":
            raise ToolError("An active S3 bucket is required")
        if bucket["publicRead"] != enabled:
            bucket = await call(
                "PATCH",
                path,
                {"publicRead": enabled},
                headers={"If-Match": str(bucket["revision"])},
            )
        return {
            key: bucket[key]
            for key in ("id", "name", "readConnectionId", "publicRead", "revision")
        }

    @mcp.tool(annotations=ADD)
    async def add_ingress_route(
        pool_id: Id,
        backend_pool_id: Id,
        hostname: str,
        path_prefix: str = "/",
        tls: Literal["automatic", "disabled"] = "automatic",
    ) -> Record:
        """Add a domain/path rule to an existing ingress backend. For delivery-managed applications define routes in ingress.yaml and select the pool with configure_delivery."""
        path = f"/traffic/pools/{pool_id}"
        pool = await call("GET", path)
        spec = pool["spec"]
        if not any(backend["id"] == backend_pool_id for backend in spec["backends"]):
            raise ToolError("Backend does not exist in this ingress pool")
        hostname = hostname.rstrip(".").lower().encode("idna").decode("ascii")
        fields = {
            "hostname": hostname,
            "pathPrefix": path_prefix,
            "backendPoolId": backend_pool_id,
            "tls": tls,
        }
        for route in spec["routes"]:
            if route["hostname"] == hostname and route["pathPrefix"] == path_prefix:
                if all(route[key] == value for key, value in fields.items()):
                    return route
                raise ToolError("A route already serves this hostname and path")
        route_id = "route_" + uuid4().hex
        saved = await call(
            "PUT",
            path,
            {
                "revision": pool["revision"],
                "spec": {
                    **spec,
                    "routes": [*spec["routes"], {"id": route_id, **fields}],
                },
            },
        )
        return next(
            route for route in saved["spec"]["routes"] if route["id"] == route_id
        )

    @mcp.tool(annotations=READ)
    async def get_ingress_status(pool_id: Id) -> Record:
        """Check ingress rollout to nodes and the certificate state for public routes."""
        path = f"/traffic/pools/{pool_id}"
        return {
            "deployments": await call("GET", path + "/deployments"),
            "certificates": await call("GET", path + "/certificates"),
        }

    @mcp.tool(annotations=READ)
    async def get_delivery(application_id: Id) -> Record:
        """List delivery environments, current settings, operations and release summaries."""
        value = await call("GET", f"/applications/{application_id}/delivery")
        return {
            **value,
            "operations": [operation_view(row) for row in value.get("operations", [])],
            "releases": [
                {
                    key: release[key]
                    for key in ("id", "commitSha", "buildId", "createdAt")
                }
                for release in value["releases"]
            ],
        }

    @mcp.tool(annotations=CHANGE)
    async def configure_delivery(
        application_id: Id,
        environment_id: Id,
        expected_revision: Revision,
        hosts: Hosts | None = None,
        resources: dict[str, Id] | None = None,
        secrets: dict[str, Id] | None = None,
        ingress_pool_id: Id | None = None,
        observability_zone_id: Id | None = None,
        public_ip_ingress: bool = False,
        placement_mode: Literal["auto", "manual"] | None = None,
    ) -> Record:
        """Replace settings using configurationRevision from get_delivery. Omit hosts for auto selection from authorized application VPS. For manual mode, hosts are explicit VPS IDs, never names. Inspect get_delivery.placementModes before using auto against an older server. Resources map manifest resource keys to platform IDs. Secrets map component/VARIABLE to secret IDs. Omitted settings are cleared."""
        return await call(
            "PUT",
            f"/applications/{application_id}/environments/{environment_id}/delivery-configuration",
            {
                "expectedRevision": expected_revision,
                "configuration": {
                    "hosts": hosts or [],
                    "placementMode": placement_mode
                    or ("manual" if hosts is not None else "auto"),
                    "resources": resources or {},
                    "secrets": secrets or {},
                    "ingressPoolId": ingress_pool_id,
                    "observabilityZoneId": observability_zone_id,
                    "publicIpIngress": public_ip_ingress,
                },
            },
        )

    @mcp.tool(annotations=ADD)
    async def start_build(application_id: Id, idempotency_key: RequestKey) -> Record:
        """Queue a build of the repository's configured ref. Use the same key to retry this intent."""
        return await call(
            "POST",
            f"/applications/{application_id}/builds",
            headers={"Idempotency-Key": idempotency_key},
        )

    @mcp.tool(annotations=ADD)
    async def plan_deployment(
        application_id: Id,
        environment_id: Id,
        release_id: Id,
        schema_compatible: bool = False,
    ) -> Record:
        """Preview placement, quotas and validation errors. Set schema_compatible only after verifying migrations against both releases."""
        return await call(
            "POST",
            f"/applications/{application_id}/environments/{environment_id}/deployment-plans",
            {"releaseId": release_id, "schemaCompatible": schema_compatible},
        )

    @mcp.tool(annotations=CHANGE)
    async def apply_deployment(
        application_id: Id,
        environment_id: Id,
        plan_id: Id,
        idempotency_key: RequestKey,
    ) -> Record:
        """Start the rollout for an inspected plan. Use the same key to retry this intent."""
        return await call(
            "POST",
            f"/applications/{application_id}/environments/{environment_id}/deployments",
            {"planId": plan_id},
            headers={"Idempotency-Key": idempotency_key},
        )

    @mcp.tool(annotations=READ)
    async def get_delivery_operation(application_id: Id, operation_id: Id) -> Record:
        """Read build or rollout status, steps, errors and release ID when available."""
        return operation_view(
            await call(
                "GET",
                f"/applications/{application_id}/delivery/operations/{operation_id}",
            )
        )

    @mcp.tool(annotations=READ)
    async def get_delivery_step_logs(
        application_id: Id,
        operation_id: Id,
        step_id: Id,
        cursor: Annotated[str, Field(max_length=2048)] | None = None,
        limit: Annotated[int, Field(ge=1, le=65536)] = 65536,
    ) -> Record:
        """Read a bounded page of redacted step logs. Use the returned nextCursor; unavailableReason describes old or unsupported capture. Never retry a build or migration just to obtain logs."""
        query = {"limit": limit}
        if cursor is not None:
            query["cursor"] = cursor
        return await call(
            "GET",
            f"/applications/{application_id}/delivery/operations/{operation_id}/steps/{step_id}/logs?"
            + urlencode(query),
        )

    @mcp.tool(annotations=READ)
    async def wait_delivery_operation(
        application_id: Id,
        operation_id: Id,
        seconds: Annotated[int, Field(ge=1, le=60)] = 30,
    ) -> Record:
        """Wait up to seconds for the SAME build/deploy/undeploy operation. Returns bounded status/steps. A running result means continue waiting, never start another operation."""
        import time

        deadline = time.monotonic() + seconds
        while True:
            result = await call(
                "GET",
                f"/applications/{application_id}/delivery/operations/{operation_id}",
            )
            if (
                result["status"] not in {"queued", "running"}
                or time.monotonic() >= deadline
            ):
                return operation_view(result)
            await anyio.sleep(min(2, max(0, deadline - time.monotonic())))

    from .mcp_application import register_application_tools

    register_application_tools(mcp, call, operation_view)
    return mcp
