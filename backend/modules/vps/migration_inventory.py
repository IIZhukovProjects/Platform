"""Authoritative migration inventory, including stopped and retained workloads."""

import hashlib
import json
from sqlalchemy import select

from platform_backend.modules.delivery.repository import (
    environments,
    jobs as delivery_jobs,
)
from platform_backend.modules.data.infra_repository import nodes, targets
from platform_backend.modules.data.repository import resources, clusters
from platform_backend.modules.observability.repository import (
    zones,
    deployments,
    delivery_safety_configurations,
)
from platform_backend.modules.network.repository import delivery_safety_configuration
from platform_backend.modules.traffic.repository import pools


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def item(kind, identity, label, payload, blockers=()):
    return {
        "id": kind + ":" + identity,
        "kind": kind,
        "label": label,
        "method": {
            "application": "rolling-with-gateway",
            "data": "cold-preserve",
            "ingress": "prepare-cutover-drain",
            "configuration": "replace-host-reference",
            "refresh": "refresh-data-connections",
        }.get(kind, "dedicated-infrastructure"),
        "blockers": list(blockers),
        "payload": payload,
    }


def protected_kind(app_id, app, controller, platform_projects):
    if app_id == controller and controller:
        return "vpn"
    if app.get("projectId") in platform_projects or any(
        app.get("labels", {}).get(key) in ("true", "platform", "system", "control")
        for key in ("system", "platform", "type", "role")
    ):
        return "platform"
    return None


def inventory(store, source, connection):
    workloads, infrastructure, excluded = [], [], []
    monitors = delivery_safety_configurations(connection)
    platform_projects = {m.platformProjectId for m in monitors if m.platformProjectId}
    _, network = delivery_safety_configuration(connection)
    controller = (
        network.controller.applicationId if network and network.controller else None
    )
    from platform_backend.modules.projects.repository import (
        applications,
        environments as catalog_environments,
    )

    app_rows = {
        row["id"]: json.loads(row["payload"])
        for row in connection.execute(select(applications)).mappings()
    }
    env_apps = dict(
        connection.execute(
            select(catalog_environments.c.id, catalog_environments.c.application_id)
        )
        .tuples()
        .all()
    )
    for raw in connection.scalars(select(environments.c.payload)):
        state = json.loads(raw)
        active = state.get("active") or (state.get("suspended") or {}).get("active")
        config = state.get("configuration") or {}
        involved = bool(
            active
            and (
                active["gateway"]["vpsId"] == source
                or any(endpoint["vpsId"] == source for endpoint in active["instances"])
            )
        )
        configured = source in config.get("hosts", [])
        reserved = source in state.get("pendingReservations", {})
        if not (involved or configured or reserved):
            continue
        app_id = env_apps.get(state["id"])
        app = app_rows.get(app_id, {})
        payload = {
            "applicationId": app_id,
            "environmentId": state["id"],
            "revision": state["revision"],
            "stateHash": digest(state),
        }
        label = app.get("name", app_id or state["id"]) + " / " + state["id"]
        blockers = []
        if state.get("operationId") or state.get("needsAttention"):
            blockers.append("Environment has an active or unresolved operation")
        protection = protected_kind(app_id, app, controller, platform_projects)
        if protection == "vpn":
            excluded.append(item("vpn", app_id, label, payload))
        elif protection == "platform":
            infrastructure.append(
                item(
                    "platform" if involved else "platform-configuration",
                    state["id"],
                    label,
                    payload,
                    blockers
                    + (
                        [
                            "Active protected application requires an explicit infrastructure delivery provider"
                        ]
                        if involved
                        else []
                    ),
                )
            )
        else:
            workloads.append(
                item(
                    "paused-application"
                    if state.get("suspended") and involved
                    else "application"
                    if involved
                    else "configuration",
                    state["id"],
                    label,
                    payload,
                    blockers,
                )
            )
    data_resources = [
        json.loads(raw) for raw in connection.scalars(select(resources.c.payload))
    ]
    cluster_rows = {
        row["id"]: json.loads(row["payload"])
        for row in connection.execute(select(clusters)).mappings()
    }
    source_clusters = set()
    for raw in connection.scalars(
        select(nodes.c.payload).where(nodes.c.vps_id == source)
    ):
        from platform_backend.modules.data.models import NodeAssignment
        from platform_backend.common.errors import DomainError
        from pydantic import ValidationError

        try:
            node = NodeAssignment.model_validate_json(raw).model_dump(mode="json")
        except ValidationError:
            raise DomainError(
                "conflict", "Reconcile invalid data node metadata before VPS migration"
            ) from None
        cluster = cluster_rows.get(node["clusterId"], {})
        owned_resources = [
            resource
            for resource in data_resources
            if resource["clusterId"] == node["clusterId"]
        ]
        internal = any(resource.get("platformInternal") for resource in owned_resources)
        internal = internal or any(
            binding.get("projectId") in platform_projects
            for binding in cluster.get("bindings", [])
        )
        entry = item(
            "platform-data" if internal else "data",
            node["id"],
            cluster.get("name", node["clusterId"]),
            {
                "node": node,
                "nodeHash": digest(node),
                "clusterId": node["clusterId"],
                "clusterRevision": cluster.get("revision"),
            },
        )
        (infrastructure if internal else workloads).append(entry)
        if not internal:
            source_clusters.add(node["clusterId"])
    selected_resources = {
        resource["id"]: resource["clusterId"] for resource in data_resources
    }
    for raw in connection.scalars(select(environments.c.payload)):
        state = json.loads(raw)
        selected = set(
            ((state.get("configuration") or {}).get("resources") or {}).values()
        )
        active = state.get("active") or (state.get("suspended") or {}).get("active")
        if active:
            raw_job = connection.scalar(
                select(delivery_jobs.c.payload).where(
                    delivery_jobs.c.id == active["deploymentId"]
                )
            )
            if raw_job:
                selected.update(
                    (json.loads(raw_job).get("dependencies") or {}).get("resources", [])
                )
        paused = state.get("suspended") or {}
        selected.update(paused.get("data", {}).get("resourceIds", []))
        selected.update(c["id"] for c in paused.get("data", {}).get("clusters", []))
        for key, proof in paused.get("versions", {}).items():
            if key.startswith("existing-data:") and isinstance(proof, list):
                if proof and isinstance(proof[0], str):
                    selected.add(proof[0])
                selected.update(
                    c["clusterId"]
                    for c in proof[2:]
                    if isinstance(c, dict) and c.get("clusterId")
                )
        dependencies = source_clusters.intersection(
            selected | {selected_resources.get(identity) for identity in selected}
        )
        if not dependencies:
            continue
        app_id = env_apps.get(state["id"])
        protection = protected_kind(
            app_id, app_rows.get(app_id, {}), controller, platform_projects
        )
        if protection:
            for entry in workloads:
                if (
                    entry["kind"] == "data"
                    and entry["payload"]["clusterId"] in dependencies
                ):
                    entry["blockers"].append(
                        "Protected "
                        + protection
                        + " consumes this cluster; use its dedicated infrastructure pipeline"
                    )
            continue
        if state.get("suspended"):
            if not any(
                entry["kind"] == "paused-application"
                and entry["payload"]["environmentId"] == state["id"]
                for entry in workloads
            ):
                app_id = env_apps.get(state["id"])
                workloads.append(
                    item(
                        "paused-consumer",
                        state["id"],
                        app_rows.get(app_id, {}).get("name", state["id"]),
                        {
                            "applicationId": app_id,
                            "environmentId": state["id"],
                            "revision": state["revision"],
                            "clusterIds": sorted(dependencies),
                        },
                    )
                )
        elif active and not any(
            entry["kind"] == "application"
            and entry["payload"]["environmentId"] == state["id"]
            for entry in workloads
        ):
            app_id = env_apps.get(state["id"])
            if app_rows.get(app_id, {}).get("projectId") in platform_projects:
                for entry in workloads:
                    if (
                        entry["kind"] == "data"
                        and entry["payload"]["clusterId"] in dependencies
                    ):
                        entry["blockers"].append(
                            "Platform consumes this cluster; use its dedicated infrastructure pipeline"
                        )
            else:
                blockers = (
                    ["Consumer has an unresolved operation"]
                    if state.get("operationId") or state.get("needsAttention")
                    else []
                )
                workloads.append(
                    item(
                        "refresh",
                        state["id"],
                        app_rows.get(app_id, {}).get("name", state["id"]),
                        {
                            "applicationId": app_id,
                            "environmentId": state["id"],
                            "revision": state["revision"],
                            "releaseId": active["releaseId"],
                            "stateHash": digest(state),
                        },
                        blockers,
                    )
                )
    for raw in connection.scalars(
        select(targets.c.payload).where(targets.c.vps_id == source)
    ):
        from platform_backend.modules.data.models import BackupTarget

        try:
            target = BackupTarget.model_validate_json(raw).model_dump(mode="json")
        except ValueError:
            from platform_backend.common.errors import DomainError

            raise DomainError(
                "conflict",
                "Reconcile invalid backup target metadata before VPS migration",
            ) from None
        if target.get("status") == "active":
            workloads.append(
                item(
                    "backup-target",
                    target["id"],
                    target.get("name", target["id"]),
                    {"target": target},
                )
            )
    for row in connection.execute(select(pools)).mappings():
        pool = json.loads(row["payload"])
        spec = pool.get("spec", pool)
        if any(node["vpsId"] == source for node in spec["nodes"]):
            workloads.append(
                item(
                    "ingress",
                    row["id"],
                    spec["name"],
                    {
                        "poolId": row["id"],
                        "revision": row["revision"],
                        "spec": spec,
                    },
                )
            )
        unmanaged = [
            b["id"]
            for b in spec["backends"]
            if any(r["vpsId"] == source for r in b["replicas"])
        ]
        # Application rollout owns its public backend changes. The final gate
        # still rejects any remaining replica references after workload cutover.
        from platform_backend.infrastructure.delivery.routes import route_identity
        from types import SimpleNamespace

        owned = set()
        for raw in connection.scalars(select(environments.c.payload)):
            state = json.loads(raw)
            if any(
                i["kind"] == "application"
                and i["payload"]["environmentId"] == state["id"]
                for i in workloads
            ):
                active = state.get("active") or {}
                owned.update(
                    route_identity(SimpleNamespace(id=state["id"]), p["component"])
                    for p in active.get("instances", [])
                )
        from platform_backend.modules.projects.repository import services

        service_rows = {
            row["id"]: json.loads(row["payload"])
            for row in connection.execute(select(services)).mappings()
        }
        protected_backends = set()
        for backend in spec["backends"]:
            replicas = [
                replica for replica in backend["replicas"] if replica["vpsId"] == source
            ]
            if not replicas or backend["projectId"] not in platform_projects:
                continue
            catalog_service = service_rows.get(backend["serviceId"], {})
            port = {"platform-ui": 18101, "platform-public-s3": 8000}.get(backend["id"])
            if (
                port
                and catalog_service.get("key") == backend["id"]
                and catalog_service.get("applicationId") == backend["applicationId"]
                and all(replica["port"] == port for replica in replicas)
            ):
                protected_backends.add(backend["id"])
                infrastructure.append(
                    item(
                        "platform-publication",
                        row["id"] + ":" + backend["id"],
                        backend["id"],
                        {
                            "poolId": row["id"],
                            "revision": row["revision"],
                            "spec": spec,
                            "backendId": backend["id"],
                        },
                        [
                            "Public Platform routing requires its native installation migration"
                        ],
                    )
                )
            elif backend["id"] == "grafana":
                from platform_backend.modules.observability.repository import (
                    grafana_port,
                )

                for monitor in monitors:
                    if monitor.platformProjectId != backend["projectId"]:
                        continue
                    site_ids = list(
                        connection.scalars(
                            select(deployments.c.id).where(
                                deployments.c.zone_id == monitor.zoneId,
                                deployments.c.host_id == source,
                            )
                        )
                    )
                    if len(site_ids) == 1 and all(
                        replica["port"] == grafana_port(site_ids[0])
                        for replica in replicas
                    ):
                        protected_backends.add(backend["id"])
                        infrastructure.append(
                            item(
                                "observability-publication",
                                row["id"] + ":" + monitor.zoneId,
                                "Grafana",
                                {
                                    "zoneId": monitor.zoneId,
                                    "poolId": row["id"],
                                    "revision": row["revision"],
                                    "spec": spec,
                                },
                                [
                                    "Public Grafana routing requires its matching zone migration"
                                ],
                            )
                        )
        if set(unmanaged) - owned - protected_backends:
            workloads.append(
                item(
                    "traffic-backend",
                    row["id"],
                    spec["name"],
                    {"poolId": row["id"], "spec": spec},
                    [
                        "Public backend references require an owning application migration"
                    ],
                )
            )
    for row in connection.execute(select(zones)).mappings():
        zone = json.loads(row["payload"])
        placements = [zone.get("primary"), zone.get("recovery")]
        native = connection.execute(
            select(deployments.c.site).where(
                deployments.c.zone_id == row["id"],
                deployments.c.host_id == source,
            )
        ).all()
        if native or any(p and p["vpsId"] == source for p in placements):
            infrastructure.append(
                item(
                    "observability",
                    row["id"],
                    row["name"],
                    {
                        "zone": zone,
                        "sourceNativeInstanceIds": [
                            row["id"] + "-" + site for (site,) in native
                        ],
                    },
                )
            )
    for monitor in monitors:
        if source == monitor.vpsId or source in monitor.platformApiVpsIds:
            infrastructure.append(
                item(
                    "monitoring"
                    if source == monitor.vpsId
                    else "platform-monitor-reference",
                    monitor.zoneId,
                    monitor.zoneId,
                    {
                        "configuration": monitor.model_dump(mode="json"),
                        "sourceNativeInstanceIds": ["obs-mon-" + monitor.zoneId]
                        if source == monitor.vpsId
                        else [],
                    },
                )
            )
    mesh = store.network(connection=connection)
    vpn_hosts = set()
    if mesh.get("hub_host"):
        vpn_hosts.add(mesh["hub_host"]["id"])
    if network:
        vpn_hosts.update(
            p.vpsId
            for p in (*network.proxies, *network.ingresses, *network.topology.gateways)
        )
        vpn_hosts.update(h for pool in network.topology.pools for h in pool.exits)
        if network.controller:
            vpn_hosts.add(network.controller.vpsId)
    if source in vpn_hosts:
        excluded.append(item("network", source, "VPN / shared network", {}))
    return {
        "workloads": sorted(workloads, key=lambda x: x["id"]),
        "infrastructure": sorted(infrastructure, key=lambda x: x["id"]),
        "excluded": sorted(excluded, key=lambda x: x["id"]),
    }
