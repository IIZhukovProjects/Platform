"""Public bounded listener proof. No query data, keys or provider-health claim."""

import hashlib
import json
import math
import re

FEATURE = "internet-wg-dns-v1"
PROTOCOL = "gateway-dns-listener-v1"
FIELDS = {
    "protocol",
    "nodeId",
    "componentId",
    "interface",
    "requestHash",
    "generation",
    "revision",
    "sequence",
    "checkedAt",
    "validUntil",
    "boundSockets",
    "metrics",
}


def request_digest(payload):
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
                allow_nan=False,
            ).encode()
        ).hexdigest()
    )


def requirement(payload):
    node = payload.get("nodeId")
    config = payload.get("controllerView", {}).get("configuration", {})
    matches = [i for i in config.get("ingresses", []) if i.get("vpsId") == node]
    if len(matches) > 1:
        raise ValueError("Duplicate DNS ingress authority")
    return (
        matches[0]
        if matches and matches[0].get("directProfileId") is not None
        else None
    )


def validate_receipt(
    value,
    *,
    node=None,
    generation=None,
    revision=None,
    sequence=None,
    interface=None,
    request=None,
    now=None,
    bound_sockets=None,
):
    if (
        not isinstance(value, dict)
        or set(value) != FIELDS
        or value["protocol"] != PROTOCOL
    ):
        raise ValueError("Invalid gateway DNS proof fields")
    if (
        not isinstance(value["nodeId"], str)
        or re.fullmatch(r"[a-zA-Z0-9_-]{1,70}", value["nodeId"]) is None
        or not isinstance(value["interface"], str)
        or re.fullmatch(r"wg-[a-z0-9-]{1,11}", value["interface"]) is None
        or value["interface"] in ("wg-access", "wg-platform")
        or value["componentId"]
        != hashlib.sha256(
            (value["nodeId"] + ":" + value["interface"]).encode()
        ).hexdigest()[:24]
        or not isinstance(value["requestHash"], str)
        or re.fullmatch(r"sha256:[a-f0-9]{64}", value["requestHash"]) is None
    ):
        raise ValueError("Invalid gateway DNS identity")
    for key in ("generation", "revision", "sequence"):
        if type(value[key]) is not int or not 1 <= value[key] < (
            2**32 if key != "generation" else 2**63
        ):
            raise ValueError("Invalid gateway DNS version")
    for key in ("checkedAt", "validUntil"):
        if (
            type(value[key]) not in (int, float)
            or not math.isfinite(value[key])
            or value[key] <= 0
        ):
            raise ValueError("Invalid gateway DNS time")
    if not 0 < value["validUntil"] - value["checkedAt"] <= 60:
        raise ValueError("Unbounded gateway DNS proof")
    if (
        type(value["boundSockets"]) is not int
        or not 2 <= value["boundSockets"] <= 16
        or value["boundSockets"] % 2
    ):
        raise ValueError("Invalid gateway DNS listeners")
    counters = value["metrics"]
    if (
        not isinstance(counters, dict)
        or set(counters) != {"requestsTotal", "answersTotal", "failedTotal", "inflight"}
        or any(type(n) is not int or not 0 <= n < 2**63 for n in counters.values())
        or counters["inflight"] > 128
        or counters["answersTotal"] + counters["failedTotal"] + counters["inflight"]
        > counters["requestsTotal"]
    ):
        raise ValueError("Invalid gateway DNS counters")
    for key, expected in (
        ("nodeId", node),
        ("generation", generation),
        ("revision", revision),
        ("sequence", sequence),
        ("interface", interface),
        ("boundSockets", bound_sockets),
    ):
        if expected is not None and value[key] != expected:
            raise ValueError("Gateway DNS proof authority differs")
    if request is not None and value["requestHash"] != request_digest(request):
        raise ValueError("Gateway DNS request differs")
    if now is not None and not (
        value["checkedAt"] <= now + 2 and now < value["validUntil"]
    ):
        raise ValueError("Gateway DNS proof not current")
    return value
