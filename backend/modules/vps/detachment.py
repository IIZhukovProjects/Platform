"""Detach only an empty host, using delivery state and native ownership inventory."""

import hashlib
import json

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.vps.client import AgentHTTPError


def require_no_consumers(store, identity):
    from platform_backend.modules.data.repository import vps_data_consumers
    from platform_backend.modules.delivery.repository import vps_consumers
    from platform_backend.modules.traffic.repository import vps_public_consumers

    if vps_consumers(store.engine, identity):
        raise DomainError(
            "conflict", "Stop or relocate application deployments before detaching"
        )
    if vps_data_consumers(store.engine, identity):
        raise DomainError(
            "conflict", "Move data instances and backup repositories before detaching"
        )
    if vps_public_consumers(store.engine, identity):
        raise DomainError(
            "conflict", "Remove public proxy nodes and replicas before detaching"
        )
    if store.network().get("hub_host", {}).get("id") == identity:
        raise DomainError(
            "conflict", "Move the shared network/DNS hub before detaching"
        )


def read_inventory(store, row):
    from .access import agent_client

    client = agent_client(store, row)
    try:
        try:
            value = client.request("GET", "/v1/delivery/inventory")
        except AgentHTTPError as error:
            if error.status_code == 404:
                raise DomainError(
                    "conflict", "Upgrade the VPS agent for delivery inventory"
                ) from None
            raise
    except DomainError:
        raise
    except Exception:
        raise DomainError(
            "upstream_unavailable",
            "Cannot verify delivery containers; detach is blocked",
        ) from None
    finally:
        client.close()
    if (
        not isinstance(value, dict)
        or type(value.get("version")) is not int
        or value["version"] != 1
        or not isinstance(value.get("instances"), list)
        or type(value.get("legacyProjectCount")) is not int
        or value["legacyProjectCount"] < 0
    ):
        raise DomainError(
            "upstream_unavailable", "Incomplete delivery inventory; detach is blocked"
        )
    if value["legacyProjectCount"]:
        raise DomainError(
            "conflict", "Legacy Compose projects require migration before detaching"
        )
    if value["instances"]:
        raise DomainError(
            "conflict",
            "Delivery containers remain on the VPS; clean up through application delivery",
        )
    return {"version": 1, "instances": [], "legacyProjectCount": 0}


def inventory_fingerprint(inventory):
    return hashlib.sha256(
        json.dumps(inventory, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
