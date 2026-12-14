"""Read project telemetry through a private, tenant-bound gateway."""

import json
import time
from ipaddress import IPv4Address
from urllib.parse import urlencode

import httpx
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.http import create_http_client

from .metrics_gateway import INCOMPLETE_WARNING, READ_MODE_HEADER, metrics_read_key
from .otlp_gateway import (
    INFRASTRUCTURE_SCOPE,
    JSON,
    query_media_type,
    MAX_QUERY_RESPONSE,
    issue_token,
    query_target,
    read_key,
)
from .repository import AVAILABLE_SITE_HA_VERSION, READ_BUNDLE_VERSION, ingestion_port, metrics_sidecar_port


class ProjectQueries:
    def __init__(self, zones, client_factory=None, *, metrics_sidecars=frozenset()):
        self.zones = zones
        self.client_factory = client_factory or create_http_client
        self.metrics_sidecars = metrics_sidecars

    def execute(self, actor, project_id, route, params=None):
        zone_id = self.zones.assignment(actor, project_id).zoneId
        if zone_id is None:
            raise DomainError("not_found", "Project has no observability zone")
        return self.query_zone(zone_id, project_id, route, params)

    def infrastructure(self, actor, zone_id, route, params=None):
        actor.require("observability.zone.manage")
        self.zones.repository.one(zone_id)
        return self.query_zone(zone_id, INFRASTRUCTURE_SCOPE, route, params)

    def query_zone(self, zone_id, scope, route, params, *, accept=JSON, available=False):
        path = "/read/" + route
        if params is not None:
            path += "?" + urlencode(params)
        try:
            host, _, _ = query_target(path)
            if available and host != "mimir":
                raise ValueError("Available reads are only defined for metrics")
        except ValueError:
            raise DomainError("invalid_input", "Invalid observability query") from None
        records = sorted(self.zones.repository.deployment_records(zone_id),
                         key=lambda r: (r['site'] != 'primary', r['id']))
        # A site no longer receiving this tenant's samples can return a
        # successful empty result. Apply the same placement fence to the
        # Grafana proxy, API and alert worker before checking site readiness.
        config = getattr(getattr(self.zones.repository, "store", None), "config", None)
        scope_name = "infrastructure" if scope == INFRASTRUCTURE_SCOPE else scope
        primary_only = (zone_id, scope_name) in getattr(config, "observability_primary_only_reads", ())
        if primary_only:
            records = [row for row in records if row["site"] == "primary"]
            if len(records) != 1:
                raise DomainError("unavailable", "A unique primary observability site is required")
        endpoints = []
        sidecars = []
        for row in records:
            job = self.zones.job_lookup(row["job_id"])
            version = self.zones.repository.applied_version(row, job)
            if version >= READ_BUNDLE_VERSION:
                address = IPv4Address(row["mesh_ip"])
                if (
                    address.is_private
                    and not address.is_loopback
                    and not address.is_link_local
                    and not address.is_unspecified
                ):
                    endpoints.append(f"http://{address}:{ingestion_port(row['id'])}")
                    placement = (zone_id, row["id"], str(address))
                    if available and placement in self.metrics_sidecars and version >= AVAILABLE_SITE_HA_VERSION:
                        sidecars.append(f"http://{address}:{metrics_sidecar_port(row['id'])}")
        if not endpoints:
            raise DomainError("unavailable", "Project read gateway is not deployed")
        key = bytes.fromhex(self.zones.repository.signing_key(zone_id))
        if sidecars:
            token = issue_token(metrics_read_key(key), scope, int(time.time()) + 30)
            return self.fetch(sidecars, path, token, False, JSON, available=True)
        if available:
            raise DomainError("unavailable", "Available metrics are not enabled for this zone")
        token = issue_token(read_key(key), scope, int(time.time()) + 30)
        return self.fetch(
            endpoints, path, token, route.startswith("traces/") or "/traces/" in route,
            query_media_type(path, accept), strict_primary=primary_only and host == "mimir",
        )

    def fetch(self, endpoints, path, token, trace, media_type, *, available=False, strict_primary=False):
        missing = 0
        deadline = time.monotonic() + 8 if available else None
        with self.client_factory(timeout=8 if available else 10, connect_timeout=1 if available else 2) as client:
            for index, endpoint in enumerate(endpoints):
                try:
                    options = {}
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining < .25:
                            break
                        per_site = remaining / (len(endpoints) - index)
                        options["timeout"] = httpx.Timeout(per_site, connect=min(1, per_site))
                    with client.stream(
                        "GET",
                        endpoint + path,
                        headers={
                            "Authorization": "Bearer " + token,
                            "Accept": media_type,
                        },
                        **options,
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
                        if strict_primary and READ_MODE_HEADER in response.headers:
                            continue
                        if available and (response.headers.get(READ_MODE_HEADER) != "available"
                                          or response.headers.get("content-type", "").split(";", 1)[0] != JSON):
                            continue
                        data = bytearray()
                        for chunk in response.iter_bytes():
                            if deadline is not None and time.monotonic() >= deadline:
                                break
                            data.extend(chunk)
                            if len(data) > MAX_QUERY_RESPONSE:
                                raise DomainError(
                                    "invalid_input", "Query response too large"
                                )
                        if deadline is not None and time.monotonic() >= deadline:
                            continue
                        if media_type != JSON:
                            if response.headers.get("content-type", "").split(";", 1)[0] == media_type:
                                return bytes(data)
                            continue
                        try:
                            parsed = json.loads(data)
                        except (ValueError, UnicodeError):
                            continue
                        if isinstance(parsed, dict):
                            if strict_primary and "warnings" in parsed:
                                warnings = parsed["warnings"]
                                if not isinstance(warnings, list) or INCOMPLETE_WARNING in warnings:
                                    continue
                            if available:
                                warnings = parsed.get("warnings", [])
                                if (parsed.get("status") != "success" or not isinstance(parsed.get("data"), (dict, list))
                                        or ("/api/v1/status/buildinfo" not in path
                                            and (not isinstance(warnings, list)
                                                 or INCOMPLETE_WARNING not in warnings))):
                                    continue
                            return parsed
                except httpx.HTTPError:
                    continue
        if missing == len(endpoints):
            raise DomainError("not_found", "Trace not found")
        raise DomainError("upstream_unavailable", "Observability query is unavailable")
