"""Read project telemetry through a private, tenant-bound gateway."""

import json
import time
from ipaddress import IPv4Address
from urllib.parse import urlencode

import httpx
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.http import create_http_client

from .otlp_gateway import (
    INFRASTRUCTURE_SCOPE,
    MAX_QUERY_RESPONSE,
    issue_token,
    query_target,
    read_key,
)
from .repository import READ_BUNDLE_VERSION, ingestion_port


class ProjectQueries:
    def __init__(self, zones, client_factory=None):
        self.zones = zones
        self.client_factory = client_factory or create_http_client

    def execute(self, actor, project_id, route, params=None):
        zone_id = self.zones.assignment(actor, project_id).zoneId
        if zone_id is None:
            raise DomainError("not_found", "Project has no observability zone")
        return self.query_zone(zone_id, project_id, route, params)

    def infrastructure(self, actor, zone_id, route, params=None):
        actor.require("observability.zone.manage")
        self.zones.repository.one(zone_id)
        return self.query_zone(zone_id, INFRASTRUCTURE_SCOPE, route, params)

    def query_zone(self, zone_id, scope, route, params):
        path = "/read/" + route
        if params is not None:
            path += "?" + urlencode(params)
        try:
            query_target(path)
        except ValueError:
            raise DomainError("invalid_input", "Invalid observability query") from None
        records = self.zones.repository.deployment_records(zone_id)
        endpoints = []
        for row in records:
            job = self.zones.job_lookup(row["job_id"])
            if (
                job
                and job["status"] == "succeeded"
                and json.loads(job["result"]).get("bundleVersion", 0)
                >= READ_BUNDLE_VERSION
            ):
                address = IPv4Address(row["mesh_ip"])
                if (
                    address.is_private
                    and not address.is_loopback
                    and not address.is_link_local
                    and not address.is_unspecified
                ):
                    endpoints.append(f"http://{address}:{ingestion_port(row['id'])}")
        if not endpoints:
            raise DomainError("unavailable", "Project read gateway is not deployed")
        key = read_key(bytes.fromhex(self.zones.repository.signing_key(zone_id)))
        token = issue_token(key, scope, int(time.time()) + 30)
        return self.fetch(endpoints, path, token, route.startswith("traces/"))

    def fetch(self, endpoints, path, token, trace):
        missing = 0
        with self.client_factory(timeout=10, connect_timeout=2) as client:
            for endpoint in endpoints:
                try:
                    with client.stream(
                        "GET",
                        endpoint + path,
                        headers={
                            "Authorization": "Bearer " + token,
                            "Accept": "application/json",
                        },
                    ) as response:
                        if response.status_code in (400, 413, 422):
                            raise DomainError(
                                "invalid_input", "Query rejected or response too large"
                            )
                        if response.status_code == 404 and trace:
                            missing += 1
                            continue
                        if response.status_code != 200:
                            continue
                        data = bytearray()
                        for chunk in response.iter_bytes():
                            data.extend(chunk)
                            if len(data) > MAX_QUERY_RESPONSE:
                                raise DomainError(
                                    "invalid_input", "Query response too large"
                                )
                        try:
                            parsed = json.loads(data)
                        except (ValueError, UnicodeError):
                            continue
                        if isinstance(parsed, dict):
                            return parsed
                except httpx.HTTPError:
                    continue
        if missing == len(endpoints):
            raise DomainError("not_found", "Trace not found")
        raise DomainError("upstream_unavailable", "Observability query is unavailable")
