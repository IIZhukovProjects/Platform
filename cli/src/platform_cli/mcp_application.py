"""Application lifecycle MCP operations. No raw HTTP or secret reveal tool."""

import secrets
from typing import Annotated, Any, Literal

from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$")]
Revision = Annotated[int, Field(ge=0)]
Key = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
ADD = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
DELETE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)
Record = dict[str, Any]


def register_application_tools(mcp, call, operation_view):
    def grafana_view(links):
        from urllib.parse import urlsplit
        origin = urlsplit(links['explore']['metrics'])
        return {'orgId': links['orgId'], 'dashboard': origin.scheme + '://' + origin.netloc
                + '/d/platform-application?orgId=' + str(links['orgId'])}
    async def scope(application_id, environment_id=None, service_id=None):
        app = await call("GET", f"/applications/{application_id}")
        if environment_id:
            rows = await call("GET", f"/applications/{application_id}/environments")
            if not any(row["id"] == environment_id for row in rows):
                raise ToolError("Environment does not belong to application")
        if service_id:
            rows = await call("GET", f"/applications/{application_id}/services")
            if not any(row["id"] == service_id for row in rows):
                raise ToolError("Service does not belong to application")
        return app

    async def public_origin(application_id, environment_id):
        await scope(application_id, environment_id)
        delivery = await call('GET', f'/applications/{application_id}/delivery')
        state = next(r for r in delivery['environments'] if r['id'] == environment_id)
        if not state.get('active') or state.get('operationId') or state.get('needsAttention'):
            raise ToolError('A settled active deployment is required')
        environments = await call('GET', f'/applications/{application_id}/environments')
        kind = next(r['kind'] for r in environments if r['id'] == environment_id)
        release = next(r for r in delivery['releases'] if r['id'] == state['active']['releaseId'])
        hosts = release['manifest']['environments'][kind].get('ingress', [])
        if len(hosts) != 1 or hosts[0]['tls'] != 'automatic':
            raise ToolError('One declared automatic-TLS hostname is required for public verification')
        import re
        hostname = hosts[0]['hostname']
        if not re.fullmatch(r'[a-z0-9][a-z0-9.-]*[a-z0-9]', hostname):
            raise ToolError('Invalid public hostname in release')
        return 'https://' + hostname, state, release

    @mcp.tool(annotations=ADD)
    async def verify_public_poll(application_id: Id, environment_id: Id) -> Record:
        """Run the poll template's public HTTPS create/read/vote/repeat/isolation scenario on disposable test polls. Writes test votes only to newly created fixtures, never existing polls. Returns release identity, test IDs and a trace ID for telemetry verification."""
        import httpx
        import time
        from uuid import uuid4
        origin, state, release = await public_origin(application_id, environment_id)
        async with httpx.AsyncClient(base_url=origin, trust_env=False, timeout=15) as one, httpx.AsyncClient(base_url=origin, trust_env=False, timeout=15) as two:
            async def request(client, method, path, **kwargs):
                result = await client.request(method, path, **kwargs)
                if result.status_code >= 400:
                    raise ToolError(f'Public poll scenario failed: {method} {path.split("/")[2]} HTTP {result.status_code}')
                return result
            await request(one, 'GET', '/api/session')
            await request(two, 'GET', '/api/session')
            poll = (await request(one, 'POST', '/api/polls', json={'question': 'MCP lifecycle smoke', 'options': ['Works', 'Needs work']})).json()['id']
            initial = (await request(two, 'GET', '/api/polls/' + poll)).json()
            voted = (await request(two, 'POST', '/api/polls/' + poll + '/votes', json={'option_id': 0})).json()
            repeated = (await request(two, 'POST', '/api/polls/' + poll + '/votes', json={'option_id': 1})).json()
            isolated = (await request(one, 'POST', '/api/polls', json={'question': 'MCP isolation smoke', 'options': ['A', 'B']})).json()['id']
            untouched = (await request(two, 'GET', '/api/polls/' + isolated)).json()
            if initial['total'] != 0 or voted['total'] != 1 or repeated['total'] != 1 or repeated['selected'] != 0 or untouched['total'] != 0:
                raise ToolError('Public voting invariants failed')
            trace = uuid4().hex
            observed = await request(one, 'GET', '/api/polls/' + poll, headers={'traceparent': '00-' + trace + '-' + uuid4().hex[:16] + '-01'})
            return {'status': 'succeeded', 'origin': origin, 'commitSha': release['commitSha'],
                    'deploymentId': state['active']['deploymentId'], 'pollId': poll, 'isolationPollId': isolated,
                    'refreshMs': observed.json()['results_refresh_ms'], 'traceId': trace,
                    'receivedTraceId': observed.headers.get('x-trace-id'), 'observedAt': time.time(),
                    'independentHttpSessions': 2, 'realBrowserEnginesTested': 0}

    @mcp.tool(annotations=READ)
    async def inspect_public_poll_configuration(application_id: Id, environment_id: Id, poll_id: Id,
                                                 expected_refresh_ms: Annotated[int, Field(ge=100, le=60000)]) -> Record:
        """Read an existing test poll over public HTTPS and verify its current refresh interval without recording votes. Use after config publication and allow the runtime poll interval to elapse."""
        import httpx
        origin, state, release = await public_origin(application_id, environment_id)
        async with httpx.AsyncClient(trust_env=False, timeout=15) as client:
            result = await client.get(origin + '/api/polls/' + poll_id)
        if result.status_code != 200:
            raise ToolError(f'Public config check HTTP {result.status_code}')
        refresh = result.json()['results_refresh_ms']
        return {'status': 'succeeded' if refresh == expected_refresh_ms else 'pending', 'refreshMs': refresh,
                'expectedRefreshMs': expected_refresh_ms, 'deploymentId': state['active']['deploymentId'], 'commitSha': release['commitSha']}

    @mcp.tool(annotations=READ)
    async def get_application_capabilities() -> Record:
        """Describe the application workflow and ownership boundaries. Call whoami first."""
        server = await call("GET", "/application-workflow-capabilities")
        return {
            "contractVersion": 1,
            "server": server,
            "stages": ["codegen", "catalog", "database", "secret", "configuration", "delivery", "verification", "removal"],
            "secretDeclaration": {"file": "application environment manifest", "example": {"secretRef": {"id": "sec_example"}}},
            "rules": ["Keep secret IDs in the prod environment manifest; never put secret values in source or tool output.",
                      "Wait for each returned operation ID; a queued response is not completion.",
                      "Undeploy before deleting catalog entries. Preview removals and retain shared resources."],
        }

    @mcp.tool(annotations=ADD)
    async def create_application_database_cluster(application_id: Id, name: Name) -> Record:
        """Create a dedicated managed PostgreSQL single cluster, bound only to this application. Then plan and apply placement."""
        app = await scope(application_id)
        return await call("POST", "/data-clusters", {
            "name": name, "kind": "postgresql", "engine": "postgresql", "management": "managed",
            "profile": "single", "bindings": [{"projectId": app["projectId"], "applicationId": application_id}],
        })

    @mcp.tool(annotations=ADD)
    async def plan_database_placement(cluster_id: Id, host_id: Id,
                                      memory_bytes: Annotated[int, Field(ge=134217728)] = 268435456,
                                      disk_bytes: Annotated[int, Field(ge=1073741824)] = 1073741824) -> Record:
        """Preview a single-node database placement on a host from list_deployment_targets. Does not apply it."""
        return await call("POST", f"/data-clusters/{cluster_id}/placement-plans", {
            "vpsIds": [host_id], "cpu": 0.25, "memoryBytes": memory_bytes, "diskBytes": disk_bytes,
        })

    @mcp.tool(annotations=ADD)
    async def apply_database_placement(plan_id: Id, cluster_revision: Annotated[int, Field(ge=1)],
                                       spec_hash: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")],
                                       idempotency_key: Key) -> Record:
        """Apply an inspected placement plan using its specHash and current cluster revision. Wait with get_data_operation."""
        return await call("POST", f"/data-placement-plans/{plan_id}/apply", {"specHash": spec_hash},
                          headers={"If-Match": str(cluster_revision), "Idempotency-Key": idempotency_key})

    @mcp.tool(annotations=READ)
    async def get_data_operation(operation_id: Id) -> Record:
        """Read a database placement, provisioning, stop or decommission operation. Succeeded is terminal."""
        return await call("GET", f"/data-infra-jobs/{operation_id}")

    @mcp.tool(annotations=READ)
    async def inspect_database(cluster_id: Id) -> Record:
        """Read cluster metadata, logical resources and managed nodes. Contains references, not credentials."""
        return {"cluster": await call("GET", f"/data-clusters/{cluster_id}"),
                "resources": await call("GET", f"/data-clusters/{cluster_id}/resources"),
                "nodes": await call("GET", f"/data-clusters/{cluster_id}/nodes")}

    @mcp.tool(annotations=ADD)
    async def create_application_database(application_id: Id, environment_id: Id, service_id: Id,
                                          cluster_id: Id, name: Name) -> Record:
        """Create an application's logical PostgreSQL database on an existing permitted cluster. Then provision it."""
        app = await scope(application_id, environment_id, service_id)
        return await call("POST", f"/data-clusters/{cluster_id}/resources", {
            "kind": "postgresql-database", "name": name,
            "bindings": [{"projectId": app["projectId"], "applicationId": application_id,
                          "environmentId": environment_id, "serviceId": service_id}],
        })

    @mcp.tool(annotations=ADD)
    async def provision_database(resource_id: Id, idempotency_key: Key) -> Record:
        """Provision a declared database and its managed connections. Wait with get_data_operation."""
        return await call("POST", f"/data-resources/{resource_id}/provision",
                          headers={"Idempotency-Key": idempotency_key})

    @mcp.tool(annotations=ADD)
    async def generate_application_secret(application_id: Id, environment_id: Id, service_id: Id,
                                           name: str) -> Record:
        """Generate a 256-bit signing secret in memory and save it to the vault. Returns metadata only. Put returned id in prod YAML secretRef.id. Check existing metadata before retry after unknown outcome."""
        app = await scope(application_id, environment_id, service_id)
        return await call("POST", "/secrets", {
            "name": name, "description": "Application signing secret generated through MCP",
            "bindings": [{"projectId": app["projectId"], "applicationId": application_id,
                          "environmentId": environment_id, "serviceId": service_id, "runtime": True}],
            "value": secrets.token_hex(32),
        })

    @mcp.tool(annotations=ADD)
    async def register_application_configuration(application_id: Id, environment_id: Id,
                                                  service_id: Id, schema: Record) -> Record:
        """Register the schema exported by Codegen for this service/environment using the current MCP session."""
        await scope(application_id, environment_id, service_id)
        return await call("POST", "/configurations", {"serviceId": service_id, "environmentId": environment_id, "schema": schema})

    @mcp.tool(annotations=READ)
    async def get_application_configuration(configuration_id: Id) -> Record:
        """Read config schema, defaults, current published revision and non-secret values. Published is not runtime acknowledgement."""
        return await call("GET", f"/configurations/{configuration_id}")

    @mcp.tool(annotations=ADD)
    async def publish_application_configuration(configuration_id: Id, expected_revision: Revision,
                                                 values: Record) -> Record:
        """Publish non-secret dynamic values with optimistic concurrency. Does not rebuild or deploy."""
        return await call("POST", f"/configurations/{configuration_id}/revisions", {
            "expectedRevision": expected_revision, "values": values,
        })

    @mcp.tool(annotations=ADD)
    async def configure_application_documentation(application_id: Id, path: str = "docs",
                                                   manifest: str = "docs.yaml") -> Record:
        """Register repository documentation. Reuses an existing exact application/path/manifest source."""
        app = await scope(application_id)
        sources = await call("GET", "/documentation/sources")
        matches = [s for s in sources if s["applicationId"] == application_id and s["path"] == path and s["manifest"] == manifest]
        if len(matches) > 1:
            raise ToolError("Ambiguous documentation sources")
        return matches[0] if matches else await call("POST", "/documentation/sources", {
            "repositoryId": app["repositoryId"], "path": path, "manifest": manifest,
        })

    @mcp.tool(annotations=ADD)
    async def build_application_documentation(source_id: Id) -> Record:
        """Queue documentation publication. Inspect source/build afterward and compare commit to the intended release."""
        return await call("POST", f"/documentation/sources/{source_id}/builds")

    @mcp.tool(annotations=READ)
    async def inspect_application_documentation(source_id: Id) -> Record:
        """Read documentation source and recent immutable builds, including publication status and commit."""
        return {"source": await call("GET", f"/documentation/sources/{source_id}"),
                "builds": await call("GET", f"/documentation/sources/{source_id}/builds")}

    @mcp.tool(annotations=READ)
    async def inspect_application_observability(application_id: Id, service_id: Id) -> Record:
        """Inspect zone, workload identities, Grafana links and active alerts. Empty active alerts does not prove rule coverage."""
        app = await scope(application_id, service_id=service_id)
        project = app["projectId"]
        return {"zone": await call("GET", f"/projects/{project}/observability-zone"),
                "workloads": await call("GET", f"/applications/{application_id}/observability-identities"),
                "grafana": grafana_view(await call("GET", f"/projects/{project}/observability/grafana-links?serviceId={service_id}")),
                "activeAlerts": await call("GET", f"/projects/{project}/observability/active-alerts?serviceId={service_id}")}

    @mcp.tool(annotations=ADD)
    async def prepare_application_grafana(application_id: Id, service_id: Id) -> Record:
        """Prepare Grafana through the current account's normal SSO launch and verify this project's mapping/sources. Does not follow the redirect, reveal credentials, sign into a browser or enable notifications."""
        app = await scope(application_id, service_id=service_id)
        await call("GET", f"/projects/{app['projectId']}/observability-zone")
        prepared = await call("GRAFANA_PREPARE", "/")
        return {**prepared, "grafana": grafana_view(await call("GET", f"/projects/{app['projectId']}/observability/grafana-links?serviceId={service_id}"))}

    @mcp.tool(annotations=READ)
    async def query_application_telemetry(application_id: Id, signal: Literal["metrics", "logs", "trace"],
                                          service_id: Id, query: str = "", trace_id: str = "") -> Record:
        """Read scoped PromQL, LogQL or an exact trace. Omit query for canonical HTTP metrics or Loki structured-metadata filter. Custom queries must explicitly filter this service ID. Returns bounded summaries without log bodies/trace attributes."""
        app = await scope(application_id, service_id=service_id)
        base = f"/projects/{app['projectId']}/observability"
        if signal == "trace":
            import re
            if not re.fullmatch(r"[a-f0-9]{32}", trace_id):
                raise ToolError("Expected a 32-character hexadecimal trace ID")
            data = await call("GET", base + f"/traces/{trace_id}")
            spans = []
            def walk(value):
                if isinstance(value, list):
                    for row in value: walk(row)
                elif isinstance(value, dict):
                    if ('spanId' in value or 'span_id' in value) and isinstance(value.get('name'), str):
                        spans.append(value['name'][:160])
                    for row in value.values(): walk(row)
            walk(data)
            return {'traceId': trace_id, 'spans': len(spans), 'spanNames': spans,
                    'httpSpan': any(n.startswith(('GET ', 'POST ')) for n in spans),
                    'sqlSpan': any(n in {'SELECT', 'INSERT', 'UPDATE', 'DELETE', 'connect'} for n in spans)}
        if not query:
            query = ('{service_name=~".+"} | platform_service_id="' + service_id + '"' if signal == 'logs'
                     else 'sum(http_server_request_duration_count{platform_service_id="' + service_id + '"})')
        if f'platform_service_id="{service_id}"' not in query:
            raise ToolError("Query must filter platform_service_id to the requested service")
        if signal == "logs":
            import time
            now = time.time_ns()
            data = await call("POST", base + "/logs", {"query": query, "start": now - 300_000_000_000, "end": now, "limit": 10})
            entries = [v for stream in data.get('data', {}).get('result', []) for v in stream.get('values', [])]
            return {'status': data.get('status'), 'entries': len(entries),
                    'timestamps': [entry[0] for entry in entries], 'rawLogBodiesReturned': False}
        data = await call("POST", base + "/metrics", {"query": query})
        series = data.get('data', {}).get('result', [])
        labels = {'__name__', 'platform_service_id', 'platform_environment_id', 'http_route', 'http_response_status_code', 'le'}
        return {'status': data.get('status'), 'resultType': data.get('data', {}).get('resultType'), 'series': len(series),
                'samples': [{'labels': {k: v for k, v in row.get('metric', {}).items() if k in labels}, 'value': row.get('value')}
                            for row in series[:20]]}

    @mcp.tool(annotations=READ)
    async def inspect_application_ingress(application_id: Id, environment_id: Id) -> Record:
        """Read only this environment's delivery-owned routes/backends and shared node acknowledgement. Works after undeploy while catalog still exists. Route absence, not retained certificate metadata, proves detachment."""
        await scope(application_id, environment_id)
        delivery = await call('GET', f'/applications/{application_id}/delivery')
        state = next(r for r in delivery['environments'] if r['id'] == environment_id)
        pool_id = (state.get('configuration') or {}).get('ingressPoolId')
        if not pool_id:
            return {'status': 'not_configured', 'ownedRoutes': [], 'ownedBackends': []}
        pool = await call('GET', f'/traffic/pools/{pool_id}')
        backends = [b for b in pool['spec']['backends'] if b.get('applicationId') == application_id
                    and b.get('environmentId') == environment_id and b['id'].startswith('delivery_')]
        ids = {b['id'] for b in backends}
        routes = [r for r in pool['spec']['routes'] if r['backendPoolId'] in ids]
        deployments = await call('GET', f'/traffic/pools/{pool_id}/deployments')
        return {'poolId': pool_id, 'revision': pool['revision'], 'ownedRoutes': routes,
                'ownedBackends': [{'id': b['id'], 'serviceId': b.get('serviceId'), 'replicas': b['replicas']} for b in backends],
                'nodes': [{k: n.get(k) for k in ('vpsId', 'enabled', 'status', 'runtimeStatus', 'desiredRevision', 'appliedRevision')}
                          for n in deployments]}

    @mcp.tool(annotations=READ)
    async def preview_application_removal(application_id: Id) -> Record:
        """Inventory exact application-owned references before undeploy/delete. Never includes other applications or authorizes deleting a shared cluster. Archive evidence and source before applying removal."""
        app = await scope(application_id)
        summaries = await call("GET", "/configurations")
        configs = [await call("GET", f"/configurations/{r['id']}") for r in summaries if r["projectId"] == app["projectId"]]
        docs = await call("GET", "/documentation/sources")
        all_secrets = await call("GET", "/secrets")
        resources = await call("GET", "/data-resources")
        clusters = await call("GET", "/data-clusters")
        owned = lambda r: any(b.get("applicationId") == application_id for b in r.get("bindings", []))
        exclusive = lambda r: bool(r.get("bindings")) and all(b.get("applicationId") == application_id for b in r["bindings"])
        delivery = await call("GET", f"/applications/{application_id}/delivery")
        delivery['operations'] = [operation_view(row) for row in delivery['operations']]
        delivery['releases'] = [{k: row[k] for k in ('id', 'commitSha', 'buildId')} for row in delivery['releases']]
        return {"application": app, "delivery": delivery,
                "configurations": [r for r in configs if r.get("applicationId") == application_id],
                "documentation": [r for r in docs if r["applicationId"] == application_id],
                "secrets": [r for r in all_secrets if owned(r)], "resources": [r for r in resources if owned(r)],
                "dedicatedClusters": [r for r in clusters if exclusive(r)],
                "retainedSharedClusters": [r["id"] for r in clusters if owned(r) and not exclusive(r)],
                "workloads": await call("GET", f"/applications/{application_id}/observability-identities"),
                "order": ["undeploy and wait", "remove docs", "revoke config/workload credentials", "delete configs", "archive dedicated secrets/resources", "decommission dedicated cluster", "delete catalog application", "delete empty test project"],
                "githubRepository": "retained; source archive is separate from application removal"}

    @mcp.tool(annotations=DELETE)
    async def revoke_application_identity(application_id: Id, identity_id: Id) -> Record:
        """Revoke one inspected workload identity after undeploy. Backend checks application ownership."""
        await call("DELETE", f"/applications/{application_id}/observability-identities/{identity_id}")
        return {"revokedIdentityId": identity_id}

    @mcp.tool(annotations=DELETE)
    async def undeploy_application(application_id: Id, environment_id: Id, expected_revision: Revision,
                                    deployment_id: Id, idempotency_key: Key) -> Record:
        """Remove the inspected active deployment's public routes, containers, private gateway and runtime credentials. Retains data. Requires the undeploy API capability; wait with get_delivery_operation."""
        await scope(application_id, environment_id)
        return operation_view(await call("POST", f"/applications/{application_id}/environments/{environment_id}/undeployments", {
            "expectedRevision": expected_revision, "deploymentId": deployment_id,
        }, headers={"Idempotency-Key": idempotency_key}))

    @mcp.tool(annotations=DELETE)
    async def resume_application_undeployment(application_id: Id, operation_id: Id) -> Record:
        """Resume the same needs_attention undeployment after fixing its blocker. Never starts an unrelated removal."""
        return operation_view(await call("POST", f"/applications/{application_id}/undeployments/{operation_id}/resume"))

    @mcp.tool(annotations=DELETE)
    async def remove_application_configuration(application_id: Id, configuration_id: Id,
                                               expected_revision: Revision) -> Record:
        """After undeploy, revoke config credentials and delete an unused config with revision protection. Does not bypass active-release guards."""
        await scope(application_id)
        current = await call("GET", f"/configurations/{configuration_id}")
        if current.get("applicationId") != application_id:
            raise ToolError("Configuration does not belong to application")
        credentials = await call("GET", f"/configurations/{configuration_id}/credentials")
        for credential in credentials:
            if not credential.get("revokedAt") and not credential.get("revoked"):
                await call("DELETE", f"/configurations/{configuration_id}/credentials/{credential['id']}")
        await call("DELETE", f"/configurations/{configuration_id}", headers={"If-Match": str(expected_revision)})
        return {"deletedConfigurationId": configuration_id}

    @mcp.tool(annotations=DELETE)
    async def remove_application_documentation(application_id: Id, source_id: Id, expected_revision: Annotated[int, Field(ge=1)]) -> Record:
        """Delete exactly this application's documentation source after archiving evidence."""
        await scope(application_id)
        source = await call("GET", f"/documentation/sources/{source_id}")
        if source["applicationId"] != application_id:
            raise ToolError("Documentation does not belong to application")
        await call("DELETE", f"/documentation/sources/{source_id}", {"revision": expected_revision})
        return {"deletedDocumentationSourceId": source_id}

    @mcp.tool(annotations=DELETE)
    async def archive_application_resource(application_id: Id, kind: Literal["secret", "database"],
                                            resource_id: Id, expected_revision: Annotated[int, Field(ge=1)]) -> Record:
        """Archive an exclusively bound application secret or database resource after undeploy. Refuses shared/unbound resources."""
        await scope(application_id)
        base = "/secrets/" if kind == "secret" else "/data-resources/"
        row = await call("GET", base + resource_id)
        bindings = row.get("bindings", [])
        if not bindings or not all(b.get("applicationId") == application_id for b in bindings):
            raise ToolError("Resource is not exclusively bound to this application")
        await call("DELETE", base + resource_id, headers={"If-Match": str(expected_revision)})
        return {"archivedId": resource_id, "kind": kind}

    @mcp.tool(annotations=DELETE)
    async def decommission_application_database(application_id: Id, cluster_id: Id,
                                                 expected_revision: Annotated[int, Field(ge=1)],
                                                 confirm_name: Name, idempotency_key: Key,
                                                 delete_data: bool = False) -> Record:
        """Permanently remove a dedicated test database cluster only. Explicit delete_data=true destroys its volumes. Refuses shared/unbound clusters."""
        await scope(application_id)
        row = await call("GET", f"/data-clusters/{cluster_id}")
        if not row.get("bindings") or not all(b.get("applicationId") == application_id for b in row["bindings"]):
            raise ToolError("Cluster is shared or not exclusively bound to this application")
        return await call("POST", f"/data-clusters/{cluster_id}/decommission", {
            "confirmName": confirm_name, "deleteData": delete_data,
        }, headers={"If-Match": str(expected_revision), "Idempotency-Key": idempotency_key})

    @mcp.tool(annotations=DELETE)
    async def delete_application_catalog(application_id: Id, expected_revision: Annotated[int, Field(ge=1)]) -> Record:
        """Delete application catalog/repository registration after undeploy and reference cleanup. Backend guards remain enforced. GitHub source repository is retained."""
        await call("DELETE", f"/applications/{application_id}", headers={"If-Match": str(expected_revision)})
        return {"deletedApplicationId": application_id}

    @mcp.tool(annotations=DELETE)
    async def delete_empty_project(project_id: Id, expected_revision: Annotated[int, Field(ge=1)]) -> Record:
        """Delete an explicitly requested empty project. Backend refuses projects with applications."""
        await call("DELETE", f"/projects/{project_id}", headers={"If-Match": str(expected_revision)})
        return {"deletedProjectId": project_id}
