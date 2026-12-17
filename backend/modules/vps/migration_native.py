"""Bounded native ownership proof; never expose container environment."""

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.vps.client import AgentHTTPError
from .access import agent_client


def read_native(store, host):
    client = agent_client(store, host)
    try:
        delivery = client.request("GET", "/v1/delivery/inventory")
        platform = client.request("GET", "/v1/platform/installation")
        docker = client.request("GET", "/v1/system").get("docker")
    except AgentHTTPError as error:
        if error.status_code == 404:
            raise DomainError(
                "conflict", "Upgrade the source agent for complete migration inventory"
            ) from None
        raise DomainError(
            "upstream_unavailable", "Native migration inventory is unavailable"
        ) from None
    except Exception:
        raise DomainError(
            "upstream_unavailable", "Native migration inventory is unavailable"
        ) from None
    finally:
        client.close()
    if (
        not isinstance(delivery, dict)
        or not isinstance(platform, dict)
        or not isinstance(docker, dict)
    ):
        raise DomainError(
            "upstream_unavailable", "Incomplete native migration inventory"
        )
    if (
        delivery.get("version") != 1
        or not isinstance(delivery.get("instances"), list)
        or len(delivery["instances"]) > 1024
        or type(delivery.get("legacyProjectCount")) is not int
        or platform.get("version") != 1
        or not isinstance(platform.get("installations"), list)
        or len(platform["installations"]) > 64
        or not isinstance(platform.get("blockers"), list)
    ):
        raise DomainError(
            "upstream_unavailable", "Incomplete native migration inventory"
        )
    import re

    if (
        docker.get("availability") != "available"
        or not isinstance(docker.get("containers"), list)
        or len(docker["containers"]) > 100
    ):
        raise DomainError(
            "upstream_unavailable", "Complete native Docker inventory is required"
        )
    finite = []
    for container in docker["containers"]:
        if (
            not isinstance(container, dict)
            or not isinstance(container.get("ID"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", container["ID"])
            or not isinstance(container.get("Names"), str)
            or len(container["Names"]) > 256
            or not isinstance(container.get("Labels"), str)
            or len(container["Labels"]) > 65536
        ):
            raise DomainError(
                "upstream_unavailable", "Incomplete native Docker ownership"
            )
        labels = dict(
            part.split("=", 1) for part in container["Labels"].split(",") if "=" in part
        )
        finite.append(
            {
                "containerId": container["ID"],
                "name": container["Names"],
                "dataInstanceId": labels.get("platform.data.instance"),
                "deliveryInstanceId": labels.get("platform.delivery.instance"),
                "publicProxyPoolId": labels.get("platform.public-proxy"),
                "composeProject": labels.get("com.docker.compose.project"),
                "composeService": labels.get("com.docker.compose.service"),
                "composeFiles": labels.get("com.docker.compose.project.config_files"),
            }
        )
    if len({c["containerId"] for c in finite}) != len(finite):
        raise DomainError("upstream_unavailable", "Duplicate native Docker identities")
    retired = platform.get("retiredInstallations", [])
    if not isinstance(retired, list) or len(retired) > 64:
        raise DomainError(
            "upstream_unavailable", "Incomplete retired native Platform proof"
        )
    retired_ids = set()
    for installation in retired:
        if (
            not isinstance(installation, dict)
            or installation.get("handover", {}).get("state") != "retired"
            or not installation.get("components")
        ):
            raise DomainError(
                "upstream_unavailable", "Incomplete retired native Platform proof"
            )
        for component in installation["components"]:
            if component.get("running") is not False or not re.fullmatch(
                r"[a-f0-9]{64}", component.get("containerId", "")
            ):
                raise DomainError(
                    "upstream_unavailable", "Invalid retired native Platform component"
                )
            retired_ids.add(component["containerId"])
    return {
        "delivery": delivery,
        "platform": platform,
        "docker": {"containers": finite},
        "retiredContainerIds": sorted(retired_ids),
        "sourceVpsId": host["id"],
    }


def add_native(snapshot, native, states, *, retained_sources=None):
    from .migration_inventory import item
    from platform_backend.infrastructure.delivery.routes import gateway_identity
    from types import SimpleNamespace

    source = native.get("sourceVpsId")
    known = set()
    for state in states:
        active = state.get("active") or (state.get("suspended") or {}).get("active")
        if active:
            if active["gateway"]["vpsId"] == source:
                known.add(gateway_identity(SimpleNamespace(id=state["id"])))
            known.update(
                endpoint["id"]
                for endpoint in active["instances"]
                if endpoint["vpsId"] == source
            )
    for container in native["delivery"]["instances"]:
        if container["id"] not in known:
            snapshot["workloads"].append(
                item(
                    "unknown-delivery",
                    container["id"],
                    container["id"],
                    {"proof": container},
                    ["Reconcile a native delivery container without a catalog owner"],
                )
            )
    known_containers = set(native.get("retiredContainerIds", [])) | {
        c["containerId"] for c in native["delivery"]["instances"] if c["id"] in known
    }
    data_instances = {
        entry["payload"]["node"]["instanceId"]
        for bucket in ("workloads", "infrastructure")
        for entry in snapshot[bucket]
        if entry["kind"] in ("data", "platform-data")
    }
    for entry in snapshot["infrastructure"]:
        data_instances.update(entry["payload"].get("sourceNativeInstanceIds", []))
    for installation in native["platform"]["installations"]:
        for component in installation.get("components", []):
            if not isinstance(component, dict) or not isinstance(
                component.get("containerId"), str
            ):
                raise DomainError(
                    "upstream_unavailable",
                    "Incomplete native Platform component ownership",
                )
            known_containers.add(component["containerId"])
    proxy_pools = {
        entry["payload"]["poolId"]
        for entry in snapshot["workloads"]
        if entry["kind"] == "ingress"
    }
    observation_instances = {
        identity
        for entry in snapshot["infrastructure"]
        for identity in entry["payload"].get("sourceNativeInstanceIds", [])
    }
    retained_sources = retained_sources or {}
    for container in native.get("docker", {}).get("containers", []):
        project = container.get("composeProject")
        files = container.get("composeFiles")
        candidates = (
            observation_instances | {retained_sources[container["containerId"]]}
            if container["containerId"] in retained_sources
            else observation_instances
        )
        if any(
            project == "pd-" + identity
            and isinstance(files, str)
            and files.endswith("/instances/" + identity + "/compose.json")
            for identity in candidates
        ):
            continue
        proxy = container.get("publicProxyPoolId")
        if proxy in proxy_pools and container["name"] == "platform-public-" + proxy:
            continue
        if (
            container["containerId"] in known_containers
            or container.get("dataInstanceId") in data_instances
        ):
            continue
        snapshot["workloads"].append(
            item(
                "unknown-native",
                container["containerId"],
                container["name"],
                {"containerId": container["containerId"]},
                [
                    "Reconcile a native container without a source-scoped migration owner"
                ],
            )
        )
    if native["delivery"]["legacyProjectCount"]:
        snapshot["workloads"].append(
            item(
                "legacy-compose",
                "source",
                "Legacy Compose",
                {},
                ["Migrate legacy Compose ownership before VPS evacuation"],
            )
        )
    for installation in native["platform"]["installations"]:
        snapshot["infrastructure"].append(
            item(
                "platform-installation",
                installation["installationId"],
                "Platform " + installation["installationId"],
                {"native": installation},
                installation.get("blockers", []),
            )
        )
    installations = [
        entry
        for entry in snapshot["infrastructure"]
        if entry["kind"] == "platform-installation"
    ]
    if len(installations) == 1:
        owner = installations[0]
        roles = {
            component.get("role")
            for component in owner["payload"]["native"].get("components", [])
        }
        grouped = [
            entry
            for entry in snapshot["infrastructure"]
            if (
                entry["kind"] == "platform-publication"
                and (
                    (entry["payload"]["backendId"] == "platform-ui" and "ui" in roles)
                    or (
                        entry["payload"]["backendId"] == "platform-public-s3"
                        and "api" in roles
                    )
                )
            )
            or (entry["kind"] == "platform-monitor-reference" and "api" in roles)
        ]
        owner["payload"]["catalogReferences"] = grouped
        snapshot["infrastructure"] = [
            entry for entry in snapshot["infrastructure"] if entry not in grouped
        ]
    for zone in [
        entry
        for entry in snapshot["infrastructure"]
        if entry["kind"] == "observability"
    ]:
        grouped = [
            entry
            for entry in snapshot["infrastructure"]
            if entry["kind"] == "observability-publication"
            and entry["payload"]["zoneId"] == zone["payload"]["zone"]["id"]
        ]
        zone["payload"]["catalogPublications"] = grouped
        snapshot["infrastructure"] = [
            entry for entry in snapshot["infrastructure"] if entry not in grouped
        ]
    for index, blocker in enumerate(native["platform"]["blockers"]):
        snapshot["infrastructure"].append(
            item("unknown-platform", str(index), "Platform inventory", {}, [blocker])
        )
    return snapshot
