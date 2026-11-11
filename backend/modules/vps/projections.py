"""Public VPS projections and secret redaction, without transport dependencies."""
from __future__ import annotations
import re
import time

PUBLIC_FIELDS = {
    "apiVersion",
    "schemaVersion",
    "kind",
    "version",
    "generation",
    "name",
    "hostId",
    "profile",
    "description",
    "listenPort",
    "hub",
    "serve",
    "split",
    "bind",
    "reenroll",
    "preserveSsh",
    "preserveDefaultRoute",
    "visibility",
    "listenPorts",
    "agent",
    "runtime",
    "network",
    "packages",
    "docker",
    "compose",
    "wireguard",
    "nginx",
    "dns",
    "ingress",
    "policies",
    "enabled",
    "port",
    "listenAddress",
    "versionPolicy",
    "dockerVersion",
    "composeVersion",
    "meshIp",
    "meshAddress",
    "address",
    "addresses",
    "cidr",
    "domain",
    "endpoint",
    "publicKey",
    "peers",
    "dnsRecords",
    "records",
    "dnsServers",
    "allowedIps",
    "allowedIPs",
    "hubIp",
    "hubAddress",
    "allowedServices",
    "terminalEnabled",
    "maintenance",
    "schedulingEnabled",
    "labels",
    "install",
    "update",
    "autoUpdate",
    "desiredVersion",
    "packageFlags",
    "firewall",
    "allowTcp",
    "allowUdp",
    "allowPorts",
    "protocol",
    "source",
    "target",
    "mode",
    "retentionDays",
    "limit",
    "limits",
    "maxConcurrentCommands",
    "maxOutputBytes",
    "maxTimeoutSeconds",
    "allowedOrigins",
}


def sanitize(value):
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            secret = bool(
                re.search("password|secret|token|private.?key|credential", key, re.I)
            ) and key not in ("credentialRef", "credentialGeneration")
            result[key] = (
                "<redacted>"
                if secret or key in ("env", "environment")
                else sanitize(item)
            )
        return result
    if isinstance(value, list):
        return [sanitize(v) for v in value]
    return value


def public_spec(value, key=None):
    if isinstance(value, dict):
        if key == "labels":
            return {str(k): str(v) for k, v in value.items()}
        if key in ("dnsRecords", "records"):
            import ipaddress

            result = {}
            for domain, address in value.items():
                try:
                    result[domain] = str(ipaddress.ip_address(address))
                except ValueError:
                    result[domain] = "<redacted>"
            return result
        return {
            k: public_spec(v, k) if k in PUBLIC_FIELDS else "<redacted>"
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [public_spec(v, key) for v in value]
    return value


def public_agent(row):
    age = None if row["last_seen"] is None else max(0, time.time() - row["last_seen"])
    freshness = "unknown" if age is None else "fresh" if age < 60 else "stale"
    status = row["status"]
    if freshness == "stale" and status == "ready":
        status = "offline"
    if status == "ready" and (
        not row["remote_identity"] or not row["observed_version"]
    ):
        status = "unknown"
    elif status == "ready" and row["observed_version"] != row["desired_version"]:
        status = "outdated"
    drift = (
        "unknown"
        if row["status"] == "needs_attention"
        else "pending"
        if row["applied_generation"] < row["desired_generation"]
        else "in-sync"
    )
    return {
        "id": row["id"],
        "hostId": row["host_id"],
        "remoteIdentity": row["remote_identity"],
        "desiredVersion": row["desired_version"],
        "observedVersion": row["observed_version"],
        "status": status,
        "desiredStatus": row.get("desired_status", "active"),
        "freshness": freshness,
        "configurationDrift": drift,
        "lastSeenAt": row["last_seen"],
        "credentialGeneration": row["credential_generation"],
        "desiredConfigGeneration": row["desired_generation"],
        "appliedConfigGeneration": row["applied_generation"],
        "revision": row["revision"],
    }


def configuration_projection(store, row):
    return public_spec(store.decrypt(row["encrypted_spec"]))
