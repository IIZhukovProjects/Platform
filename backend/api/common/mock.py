"""Shared mock transport/fixture helpers, pending further decomposition."""
from copy import deepcopy
import json
from fastapi import APIRouter
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.responses import StreamingResponse

from .fixtures import EXAMPLES


def fixture_response(entity, many=False, identity=None):
    from .contracts import ENTITY_MODELS
    model = ENTITY_MODELS[entity]
    value = model.model_validate(deepcopy(EXAMPLES[entity])).model_dump(mode="json")
    if identity:
        value["id"] = identity
    return entity_response(entity, [value], many=many)


def entity_response(entity, values, *, many=False):
    key = {"Vps": "vps", "MetricSeries": "metricSeries"}.get(entity, entity[0].lower() + entity[1:])
    collection = {
        "Project": "projects", "Application": "applications", "Environment": "environments", "Service": "services",
        "Vps": "vps", "Instance": "instances", "TerminalSession": "terminalSessions", "Repository": "repositories",
        "SourceSnapshot": "sourceSnapshots", "Build": "builds", "Artifact": "artifacts", "Release": "releases",
        "ConfigurationVersion": "configurationVersions", "DeploymentPlan": "deploymentPlans", "Deployment": "deployments",
        "Operation": "operations", "DataConnection": "dataConnections", "DataResource": "resources",
        "ResourceBinding": "resourceBindings", "AccessGrant": "accessGrants", "DatabaseSchema": "schemas",
        "DatabaseTable": "tables", "QueryResult": "queryResults", "S3Entry": "objects", "Transfer": "transfers",
        "Backup": "backups", "Secret": "secrets", "SecretBinding": "secretBindings", "CredentialMetadata": "credentials",
        "User": "users", "Membership": "memberships", "Role": "roles", "Session": "sessions", "Passkey": "passkeys",
        "Alert": "alerts", "Notification": "notifications", "MetricSeries": "metricSeries", "LogEntry": "logs",
        "AuditEvent": "auditEvents", "Overview": "overview", "Integration": "integrations",
    }[entity]
    values = [item.model_dump(mode="json") if hasattr(item, "model_dump") else item for item in values]
    references = [{"type": key, "id": value["id"]} for value in values]
    result = {"data": references if many else references[0],
              "entities": {collection: {value["id"]: value for value in values}}, "meta": {"mock": True}}
    if many:
        result["page"] = {"hasMore": False, "nextCursor": None, "total": len(values)}
    return result


def mock_stream(entity):
    payload = json.dumps(fixture_response(entity))
    return StreamingResponse(iter(["event: snapshot\ndata: " + payload + "\n\n"]), media_type="text/event-stream")


def bind_mock_router(contract, handlers):
    mocked = APIRouter()
    for route in contract.routes:
        endpoint = handlers[route.endpoint]
        if isinstance(route, APIRoute):
            mocked.add_api_route(route.path, endpoint, methods=route.methods,
                                 name=route.name, tags=route.tags,
                                 summary=route.summary, description=route.description,
                                 status_code=route.status_code)
        elif isinstance(route, APIWebSocketRoute):
            mocked.add_api_websocket_route(route.path, endpoint, name=route.name)
    return mocked


def project_catalog():
    from platform_backend.modules.projects.models import Project, Application, Environment, Service
    from platform_backend.modules.projects.service import ProjectCatalog
    return ProjectCatalog(
        [Project.model_validate(EXAMPLES["Project"])],
        [Application.model_validate(EXAMPLES["Application"])],
        [Environment.model_validate(EXAMPLES["Environment"])],
        [Service.model_validate(EXAMPLES["Service"])],
    )
