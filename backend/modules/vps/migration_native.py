"""Bounded native ownership proof; never expose container environment."""

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.vps.client import AgentHTTPError
from .access import agent_client


def read_native(store, host):
    client = agent_client(store, host)
    try:
        delivery = client.request("GET", "/v1/delivery/inventory")
        platform = client.request("GET", "/v1/platform/installation")
    except AgentHTTPError as error:
        if error.status_code == 404:
            raise DomainError("conflict", "Upgrade the source agent for complete migration inventory") from None
        raise DomainError("upstream_unavailable", "Native migration inventory is unavailable") from None
    except Exception:
        raise DomainError("upstream_unavailable", "Native migration inventory is unavailable") from None
    finally:
        client.close()
    if (delivery.get("version") != 1 or not isinstance(delivery.get("instances"), list)
            or len(delivery["instances"]) > 1024 or type(delivery.get("legacyProjectCount")) is not int
            or platform.get("version") != 1 or not isinstance(platform.get("installations"), list)
            or len(platform["installations"]) > 64 or not isinstance(platform.get("blockers"), list)):
        raise DomainError("upstream_unavailable", "Incomplete native migration inventory")
    return {"delivery": delivery, "platform": platform}


def add_native(snapshot, native, states):
    from .migration_inventory import item
    from platform_backend.infrastructure.delivery.routes import gateway_identity
    from types import SimpleNamespace
    known = set()
    for state in states:
        active = state.get("active") or (state.get("suspended") or {}).get("active")
        if active:
            known.add(gateway_identity(SimpleNamespace(id=state["id"])))
            known.update(endpoint["id"] for endpoint in active["instances"])
    for container in native["delivery"]["instances"]:
        if container["id"] not in known:
            snapshot["workloads"].append(item("unknown-delivery", container["id"], container["id"],
                {"proof": container}, ["Reconcile a native delivery container without a catalog owner"]))
    if native["delivery"]["legacyProjectCount"]:
        snapshot["workloads"].append(item("legacy-compose", "source", "Legacy Compose", {},
                                         ["Migrate legacy Compose ownership before VPS evacuation"]))
    for installation in native["platform"]["installations"]:
        snapshot["infrastructure"].append(item("platform-installation", installation["installationId"],
            "Platform " + installation["installationId"], {"native": installation}, installation.get("blockers", [])))
    for index, blocker in enumerate(native["platform"]["blockers"]):
        snapshot["infrastructure"].append(item("unknown-platform", str(index), "Platform inventory", {}, [blocker]))
    return snapshot
