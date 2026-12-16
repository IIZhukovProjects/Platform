"""Typed VPN action on the existing authenticated agent; no caller-selected executable."""

import json
import os
import stat
from pathlib import Path

PROGRAM = Path("/opt/vpn-node/venv/bin/python")
ENROLLMENT = Path("/var/lib/vpn-node/enrollment.json")


def available():
    try:
        for path in (PROGRAM, ENROLLMENT):
            info = path.stat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != 0
                or info.st_mode & 0o022
            ):
                return False
        for directory in (PROGRAM.parent, PROGRAM.parent.parent, ENROLLMENT.parent):
            info = directory.stat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != 0
                or info.st_mode & 0o022
            ):
                return False
        info = ENROLLMENT.lstat()
        return not stat.S_ISLNK(info.st_mode) and not info.st_mode & 0o077
    except OSError:
        return False


class InternetNode:
    def __init__(self, runtime, root):
        self.runtime, self.root = runtime, Path(root) / "internet"

    def apply(self, payload):
        if not available():
            raise ValueError("Node VPN package/enrollment is not installed")
        if set(payload) != {
            "nodeId",
            "controllerView",
            "catalog",
            "sequence",
            "selections",
        }:
            raise ValueError("Invalid typed node payload")
        from .dns_receipt import requirement

        if requirement(payload) is not None and not dns_available():
            raise ValueError("Gateway DNS capability is not installed")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        request = self.root / "request.json"
        self.runtime.write(request, json.dumps(payload))
        try:
            result = self.runtime.run(
                [
                    str(PROGRAM),
                    "-I",
                    "-m",
                    "vpn_node.control",
                    "--request",
                    str(request),
                ],
                timeout=120,
            )
            if len(result) > 16384:
                raise ValueError("Oversized node receipt")
            value = json.loads(result)
            allowed = {
                "nodeId",
                "revision",
                "generation",
                "deviceRevision",
                "devicePolicyHash",
                "validUntil",
                "peers",
            }
            if "wireguardMetrics" in value:
                from .wg_metrics import validate_sample

                sample = validate_sample(value["wireguardMetrics"])
                if sample["peers"] != value.get("peers"):
                    raise ValueError("WG peer metric mismatch")
                allowed.add("wireguardMetrics")
            from .dns_receipt import requirement, validate_receipt

            ingress = requirement(payload)
            needed = (
                ingress is not None
                and type(value.get("peers")) is int
                and value["peers"] > 0
            )
            if ingress is not None and not dns_available():
                raise ValueError("Gateway DNS capability is not installed")
            if needed:
                import time

                view = payload["controllerView"]
                validate_receipt(
                    value.get("gatewayDNS"),
                    node=payload["nodeId"],
                    generation=view["configuration"]["ownerGeneration"],
                    revision=view["revision"],
                    sequence=payload["sequence"],
                    interface=ingress["interface"],
                    request=payload,
                    now=time.time(),
                    bound_sockets=2 * len(ingress["serverAddresses"]),
                )
                if value["gatewayDNS"]["validUntil"] > value["validUntil"]:
                    raise ValueError("DNS proof exceeds WG lease")
                allowed.add("gatewayDNS")
            if set(value) != allowed or value["nodeId"] != payload["nodeId"]:
                raise ValueError("Unexpected node receipt")
            return value
        finally:
            request.unlink(missing_ok=True)


CAPABILITIES = ENROLLMENT.parent / "capabilities.json"


def feature_available(feature):
    if not available():
        return False
    try:
        fd = os.open(CAPABILITIES, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != 0
                or info.st_mode & 0o077
                or info.st_size > 4096
            ):
                return False
            value = json.loads(stream.read(4097))
        enrollment = json.loads(ENROLLMENT.read_text())
        return (
            isinstance(value, dict)
            and isinstance(enrollment, dict)
            and type(value.get("schemaVersion")) is int
            and value["schemaVersion"] == 1
            and isinstance(value.get("features"), list)
            and feature in value["features"]
            and isinstance(value.get("nodeId"), str)
            and bool(value["nodeId"])
            and value["nodeId"] == enrollment.get("nodeId")
        )
    except (OSError, ValueError, TypeError):
        return False


def control_instance(payload):
    import hashlib

    return (
        "internet-control-"
        + hashlib.sha256(
            json.dumps(
                [payload.get("nodeId"), payload.get("routeId")], separators=(",", ":")
            ).encode()
        ).hexdigest()[:48]
    )


def apply_control(runtime, root, payload):
    if not control_available():
        raise ValueError("Node control capability is not installed")
    expected = {
        "nodeId",
        "routeId",
        "gatewayVpsId",
        "targetVpsId",
        "revision",
        "incarnation",
        "active",
        "peerAddress",
        "localPort",
        "expiresAt",
        "key",
    }
    if set(payload) != expected:
        raise ValueError("Invalid typed control payload")
    folder = Path(root) / "internet"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    request = folder / "control-request.json"
    runtime.write(request, json.dumps(payload))
    try:
        result = runtime.run(
            [
                str(PROGRAM),
                "-I",
                "-m",
                "vpn_node.control_services",
                "--request",
                str(request),
            ],
            timeout=180,
        )
        if len(result) > 16384:
            raise ValueError("Oversized control receipt")
        value = json.loads(result)
        allowed = {
            "nodeId",
            "routeId",
            "revision",
            "incarnation",
            "active",
            "expiresAt",
            "status",
        }
        if (
            set(value) != allowed
            or any(value[key] != payload[key] for key in allowed - {"status"})
            or value["status"] != "configured"
        ):
            raise ValueError("Unexpected control receipt")
        return value
    finally:
        request.unlink(missing_ok=True)


def dns_available():
    return feature_available("internet-wg-dns-v1")


def control_available():
    return feature_available("internet-control-v1")


def transport_available():
    return feature_available("internet-transport-v1")


def transport_authority(payload):
    import re

    if not isinstance(payload, dict) or payload.get("operation") not in (
        "configure",
        "inspect",
        "withdraw",
    ):
        raise ValueError("Invalid typed transport operation")
    field = "enrollment" if payload["operation"] == "configure" else "grant"
    if set(payload) != {"operation", field} or not isinstance(payload[field], dict):
        raise ValueError("Invalid typed transport payload")
    value = payload[field]
    if (
        not isinstance(value.get("nodeId"), str)
        or not re.fullmatch(r"[a-zA-Z0-9_-]{1,70}", value["nodeId"])
        or any(
            type(value.get(key)) is not int or value[key] < 1
            for key in ("generation", "revision", "sequence", "issuedAt", "expiresAt")
        )
        or value["sequence"] > 2**32 - 1
        or not isinstance(value.get("allocation"), dict)
        or not isinstance(value["allocation"].get("id"), str)
        or not re.fullmatch(r"link_[a-f0-9]{32}", value["allocation"]["id"])
    ):
        raise ValueError("Invalid typed transport authority")
    return value


def transport_instance(payload):
    import hashlib

    value = transport_authority(payload)
    # Sequence resets across owner generations; the root guard fences all generations.
    return (
        "internet-transport-"
        + hashlib.sha256(
            json.dumps(
                [value["nodeId"], value["allocation"]["id"], value["generation"]],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()[:48]
    )


def apply_transport(runtime, root, payload):
    if not transport_available():
        raise ValueError("Node transport capability is not installed")
    authority = transport_authority(payload)
    folder = Path(root) / "internet"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    request = folder / "transport-request.json"
    runtime.write(request, json.dumps(payload))
    try:
        result = runtime.run(
            [
                str(PROGRAM),
                "-I",
                "-m",
                "vpn_node.transport_control",
                "--request",
                str(request),
            ],
            timeout=180,
        )
        if len(result) > 16384:
            raise ValueError("Oversized transport receipt")
        value = json.loads(result)
        allowed = {
            "nodeId",
            "linkId",
            "generation",
            "revision",
            "sequence",
            "expiresAt",
            "status",
        }
        status = {
            "configure": "configured",
            "inspect": "transport-healthy",
            "withdraw": "denied",
        }[payload["operation"]]
        if payload["operation"] == "inspect":
            allowed |= {"checkedAt", "protocols"}
            if "transportMetrics" in value:
                from .transport_metrics import validate_metrics

                validate_metrics(value["transportMetrics"], value.get("checkedAt"))
                allowed.add("transportMetrics")
        if (
            not isinstance(value, dict)
            or set(value) != allowed
            or value["status"] != status
            or value["linkId"] != authority["allocation"]["id"]
            or any(
                type(value[key]) is not type(authority[key])
                or value[key] != authority[key]
                for key in ("nodeId", "generation", "revision", "sequence", "expiresAt")
            )
        ):
            raise ValueError("Unexpected transport receipt")
        if payload["operation"] == "inspect" and (
            type(value["checkedAt"]) not in (int, float)
            or not authority["issuedAt"] <= value["checkedAt"] < authority["expiresAt"]
            or value["protocols"] != ["icmp4", "icmp6"]
        ):
            raise ValueError("Invalid transport health proof")
        return value
    finally:
        request.unlink(missing_ok=True)


def relay_available():
    return feature_available("internet-relay-v1")


def relay_authority(payload):
    import math
    import re

    if not isinstance(payload, dict) or payload.get("operation") not in (
        "configure",
        "inspect",
        "withdraw",
    ):
        raise ValueError("Invalid typed relay operation")
    expected = (
        {"operation", "grant", "configuration"}
        if payload["operation"] == "configure"
        else {"operation", "grant"}
    )
    if (
        set(payload) != expected
        or payload["operation"] == "configure"
        and not isinstance(payload["configuration"], dict)
    ):
        raise ValueError("Invalid typed relay payload")
    value = payload["grant"]
    fields = {
        "nodeId",
        "componentId",
        "role",
        "generation",
        "revision",
        "sequence",
        "expiresAt",
        "policyDigest",
        "layoutDigest",
    }
    if (
        not isinstance(value, dict)
        or set(value) != fields
        or not isinstance(value["nodeId"], str)
        or not re.fullmatch(r"[a-zA-Z0-9_-]{1,70}", value["nodeId"])
        or not isinstance(value["componentId"], str)
        or not re.fullmatch(r"[a-f0-9]{24}", value["componentId"])
        or value["role"] not in ("proxy", "exit")
        or any(
            type(value[k]) is not int or value[k] < 1
            for k in ("generation", "revision", "sequence")
        )
        or value["sequence"] > 2**32 - 1
        or type(value["expiresAt"]) not in (int, float)
        or not math.isfinite(value["expiresAt"])
        or value["expiresAt"] <= 0
        or any(
            not isinstance(value[k], str) or not re.fullmatch(r"[a-f0-9]{64}", value[k])
            for k in ("policyDigest", "layoutDigest")
        )
    ):
        raise ValueError("Invalid typed relay authority")
    return value


def relay_instance(payload):
    import hashlib

    value = relay_authority(payload)
    return (
        "internet-relay-"
        + hashlib.sha256(
            json.dumps(
                [value["nodeId"], value["componentId"], value["generation"]],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()[:48]
    )


def relay_fence(payload):
    value = relay_authority(payload)
    return (value["revision"] << 32) + value["sequence"]


def relay_metric_sample(value, checked):
    import math
    import re

    counters = {
        "uploadBytes",
        "downloadBytes",
        "connections",
        "denied",
        "transportErrors",
        "activeConnections",
    }
    if (
        not isinstance(value, dict)
        or set(value) != counters | {"protocol", "runId", "startedAt", "observedAt"}
        or value["protocol"] != "relay-metrics-v1"
        or not isinstance(value["runId"], str)
        or not re.fullmatch("[a-f0-9]{32}", value["runId"])
        or any(
            type(value[k]) is not int or not 0 <= value[k] <= 2**63 - 1
            for k in counters
        )
        or any(
            type(value[k]) not in (int, float) or not math.isfinite(value[k])
            for k in ("startedAt", "observedAt")
        )
        or type(checked) not in (int, float)
        or not math.isfinite(checked)
        or not 0 < value["startedAt"] <= value["observedAt"]
        or not checked - 10 <= value["observedAt"] <= checked + 2
    ):
        raise ValueError("Invalid public relay metric sample")
    return value


def origin_receipt(value, authority, checked):
    import math

    if (
        not isinstance(value, dict)
        or set(value) != {"protocol", "issuedAt", "validUntil", "families", "targets"}
        or authority["role"] != "exit"
        or value["protocol"] != "tls-origin-v1"
        or any(
            type(value[k]) not in (int, float) or not math.isfinite(value[k])
            for k in ("issuedAt", "validUntil")
        )
        or type(checked) not in (int, float)
        or not math.isfinite(checked)
        or not 0 < value["validUntil"] - value["issuedAt"] <= 30
        or value["issuedAt"] > checked + 2
        or not checked < value["validUntil"] <= authority["expiresAt"]
    ):
        raise ValueError("Invalid bounded origin receipt")
    families = value["families"]
    targets = value["targets"]
    if (
        not isinstance(families, list)
        or any(not isinstance(x, str) for x in families)
        or families != sorted(set(families))
        or not set(families) <= {"ipv4", "ipv6"}
        or not isinstance(targets, dict)
        or len(targets) > 64
    ):
        raise ValueError("Invalid origin receipt families")
    for key, values in targets.items():
        if (
            not isinstance(key, str)
            or not 1 <= len(key) <= 256
            or not isinstance(values, list)
            or not values
            or any(not isinstance(x, str) for x in values)
            or values != sorted(set(values))
            or not set(values) <= set(families)
        ):
            raise ValueError("Invalid origin receipt targets")
    return value


def apply_relay(runtime, root, payload):
    import math
    import time

    if not relay_available():
        raise ValueError("Node relay capability is not installed")
    authority = relay_authority(payload)
    folder = Path(root) / "internet"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    request = folder / "relay-request.json"
    runtime.write(request, json.dumps(payload))
    try:
        result = runtime.run(
            [
                str(PROGRAM),
                "-I",
                "-m",
                "vpn_node.relay_control",
                "--request",
                str(request),
            ],
            timeout=180,
        )
        if len(result) > 16384:
            raise ValueError("Oversized relay receipt")
        value = json.loads(result)
        allowed = set(authority) | {"status"}
        status = {
            "configure": "configured",
            "inspect": "http-ready",
            "withdraw": "denied",
        }[payload["operation"]]
        if payload["operation"] == "inspect":
            allowed |= {"protocol", "checkedAt"}
            if isinstance(value, dict) and "relayMetrics" in value:
                relay_metric_sample(value["relayMetrics"], value.get("checkedAt"))
                allowed.add("relayMetrics")
            if isinstance(value, dict) and "originHealth" in value:
                origin_receipt(value["originHealth"], authority, value.get("checkedAt"))
                allowed.add("originHealth")
        if (
            not isinstance(value, dict)
            or set(value) != allowed
            or value["status"] != status
            or any(
                value[k] != authority[k]
                or (k != "expiresAt" and type(value[k]) is not type(authority[k]))
                for k in authority
            )
            or type(value["expiresAt"]) not in (int, float)
        ):
            raise ValueError("Unexpected relay receipt")
        if payload["operation"] == "inspect" and (
            value["protocol"] != "http-relay-admission-v1"
            or type(value["checkedAt"]) not in (int, float)
            or not math.isfinite(value["checkedAt"])
            or not time.time() - 30 <= value["checkedAt"] <= time.time() + 2
            or value["checkedAt"] >= authority["expiresAt"]
        ):
            raise ValueError("Invalid relay health proof")
        return value
    finally:
        request.unlink(missing_ok=True)


def forward_available():
    return feature_available("internet-wg-forward-v1")


def forward_authority(payload):
    import hashlib
    import math
    import re

    if not isinstance(payload, dict) or payload.get("operation") not in (
        "configure",
        "withdraw",
    ):
        raise ValueError("Invalid WG forwarding operation")
    if set(payload) != (
        {"operation", "grant", "configuration"}
        if payload["operation"] == "configure"
        else {"operation", "grant"}
    ):
        raise ValueError("Invalid WG forwarding command")
    grant = payload["grant"]
    fields = {
        "nodeId",
        "generation",
        "revision",
        "sequence",
        "issuedAt",
        "expiresAt",
        "catalogRevision",
        "catalogHash",
        "paths",
    }
    if (
        not isinstance(grant, dict)
        or set(grant) != fields
        or not isinstance(grant["nodeId"], str)
        or not re.fullmatch(r"[a-zA-Z0-9_-]{1,70}", grant["nodeId"])
        or any(
            type(grant[k]) is not int or grant[k] < 1
            for k in ("generation", "revision", "sequence")
        )
        or grant["sequence"] > 2**32 - 1
        or type(grant["catalogRevision"]) is not int
        or grant["catalogRevision"] < 0
        or not isinstance(grant["catalogHash"], str)
        or not re.fullmatch(r"sha256:[a-f0-9]{64}", grant["catalogHash"])
        or any(
            type(grant[k]) not in (int, float)
            or not math.isfinite(grant[k])
            or grant[k] <= 0
            for k in ("issuedAt", "expiresAt")
        )
        or not 0 < grant["expiresAt"] - grant["issuedAt"] <= 900
        or not isinstance(grant["paths"], list)
        or len(grant["paths"]) > 65536
        or payload["operation"] == "configure"
        and not isinstance(payload["configuration"], dict)
    ):
        raise ValueError("Invalid WG forwarding authority")
    canonical = {
        **grant,
        "issuedAt": float(grant["issuedAt"]),
        "expiresAt": float(grant["expiresAt"]),
    }
    digest = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        **{
            k: canonical[k]
            for k in (
                "nodeId",
                "generation",
                "revision",
                "sequence",
                "expiresAt",
                "catalogRevision",
                "catalogHash",
            )
        },
        "grantDigest": digest,
    }


def forward_instance(payload):
    import hashlib

    a = forward_authority(payload)
    return (
        "internet-wg-forward-"
        + hashlib.sha256(
            json.dumps([a["nodeId"], a["generation"]], separators=(",", ":")).encode()
        ).hexdigest()[:48]
    )


def forward_fence(payload):
    a = forward_authority(payload)
    return (a["revision"] << 32) + a["sequence"]


def apply_forward(runtime, root, payload):
    if not forward_available():
        raise ValueError("WG forwarding capability is not installed")
    a = forward_authority(payload)
    folder = Path(root) / "internet"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    request = folder / "forward-request.json"
    runtime.write(request, json.dumps(payload))
    try:
        result = runtime.run(
            [
                str(PROGRAM),
                "-I",
                "-m",
                "vpn_node.wg_forward_control",
                "--request",
                str(request),
            ],
            timeout=180,
        )
        if len(result) > 16384:
            raise ValueError("Oversized WG forwarding receipt")
        v = json.loads(result)
        status = "configured" if payload["operation"] == "configure" else "denied"
        if (
            not isinstance(v, dict)
            or set(v) != set(a) | {"status", "installedTuples"}
            or v["status"] != status
            or any(
                type(v[k]) is not type(value) or v[k] != value for k, value in a.items()
            )
            or type(v["installedTuples"]) is not int
            or not 0 <= v["installedTuples"] <= 2 * len(payload["grant"]["paths"])
            or status == "denied"
            and v["installedTuples"] != 0
        ):
            raise ValueError("Unexpected WG forwarding receipt")
        return v
    finally:
        request.unlink(missing_ok=True)


# Session reads have a distinct fenced instance; they never advance WG-apply state.
def session_available():
    return feature_available("internet-wg-sessions-v1")


def session_instance(payload):
    import hashlib

    return (
        "internet-wg-sessions-"
        + hashlib.sha256(
            json.dumps(
                [
                    payload["nodeId"],
                    payload["controllerView"]["configuration"]["ownerGeneration"],
                ],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()[:48]
    )


def session_fence(payload):
    view = payload["controllerView"]
    return (
        (view["configuration"]["ownerGeneration"] << 64)
        + (view["revision"] << 32)
        + payload["sequence"]
    )


def read_sessions(runtime, root, payload):
    if not session_available():
        raise ValueError("Node WG session capability is not installed")
    if set(payload) != {
        "nodeId",
        "controllerView",
        "sequence",
        "deviceRevision",
        "devicePolicyHash",
        "resumeEpoch",
        "afterCursor",
        "limit",
    }:
        raise ValueError("Invalid typed WG session read payload")
    folder = Path(root) / "internet"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / "session-request.json"
    runtime.write(path, json.dumps(payload))
    try:
        output = runtime.run(
            [
                str(PROGRAM),
                "-I",
                "-m",
                "vpn_node.session_control",
                "--request",
                str(path),
            ],
            timeout=30,
        )
        if len(output) > 16384:
            raise ValueError("Oversized WG session receipt")
        from .wg_sessions_schema import validate_reply

        value = validate_reply(json.loads(output))
        view = payload["controllerView"]
        expected = dict(
            nodeId=payload["nodeId"],
            generation=view["configuration"]["ownerGeneration"],
            revision=view["revision"],
            sequence=payload["sequence"],
            deviceRevision=payload["deviceRevision"],
            devicePolicyHash=payload["devicePolicyHash"],
        )
        if (
            any(
                type(value[k]) is not type(v) or value[k] != v
                for k, v in expected.items()
            )
            or value["validUntil"] > view["validUntil"]
            or value["page"]["observedAt"] > view["validUntil"]
        ):
            raise ValueError("WG session receipt differs from request")
        if not value["reset"] and (
            value["page"]["epoch"] != payload["resumeEpoch"]
            or value["page"]["fromCursor"] != payload["afterCursor"]
        ):
            raise ValueError("WG session receipt has a different cursor")
        if len(value["page"]["events"]) > payload["limit"]:
            raise ValueError("WG session page exceeds requested limit")
        return value
    finally:
        path.unlink(missing_ok=True)
