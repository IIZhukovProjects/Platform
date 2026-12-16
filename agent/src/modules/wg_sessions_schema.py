"""Independent bounded public WG session receipt validation; no private state."""

import json
import math
import re

MAX_CURSOR = 2**63 - 1
MAX_PAGE = 32
REASONS = {"endpoint_changed", "returned_after_offline", "early_handshake"}
FEATURE = "internet-wg-sessions-v1"


def integer(value, maximum=MAX_CURSOR):
    return type(value) is int and 0 <= value <= maximum


def timestamp(value):
    return type(value) in (int, float) and math.isfinite(value) and (value > 0)


def identity(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def validate_page(value):
    """Strict receiver boundary; infrastructure/catalog proof is added by adapter."""
    if (
        not isinstance(value, dict)
        or set(value)
        != {
            "protocol",
            "epoch",
            "observedAt",
            "fromCursor",
            "throughCursor",
            "more",
            "events",
        }
        or value["protocol"] != "wireguard-sessions-v1"
        or (not identity(value["epoch"], "[a-f0-9]{32}"))
        or (not timestamp(value["observedAt"]))
        or (not integer(value["fromCursor"]))
        or (not integer(value["throughCursor"]))
        or (value["throughCursor"] < value["fromCursor"])
        or (type(value["more"]) is not bool)
        or (not isinstance(value["events"], list))
        or (len(value["events"]) > MAX_PAGE)
        or (value["more"] and (not value["events"]))
    ):
        raise ValueError("Invalid WG session event page")
    cursor = value["fromCursor"]
    for event in value["events"]:
        if (
            not isinstance(event, dict)
            or set(event) != {"cursor", "deviceId", "reason", "observedAt"}
            or (not integer(event["cursor"]))
            or (not cursor < event["cursor"] <= value["throughCursor"])
            or (not identity(event["deviceId"], "dev_[a-f0-9]{32}"))
            or (not isinstance(event["reason"], str))
            or (event["reason"] not in REASONS)
            or (not timestamp(event["observedAt"]))
            or (event["observedAt"] > value["observedAt"])
        ):
            raise ValueError("Invalid WG session event")
        cursor = event["cursor"]
    if len(json.dumps(value).encode()) > 16384:
        raise ValueError("Oversized WG event page")
    return value


def validate_reply(value):
    fields = {
        "nodeId",
        "generation",
        "revision",
        "sequence",
        "deviceRevision",
        "devicePolicyHash",
        "validUntil",
        "reset",
        "samplingPaused",
        "page",
    }
    if (
        not isinstance(value, dict)
        or set(value) != fields
        or (not identity(value["nodeId"], "[a-zA-Z0-9_-]{1,70}"))
        or (
            not all(
                (
                    integer(value[k])
                    for k in ("generation", "revision", "sequence", "deviceRevision")
                )
            )
        )
        or (min(value["generation"], value["revision"], value["sequence"]) < 1)
        or (not identity(value["devicePolicyHash"], "sha256:[a-f0-9]{64}"))
        or (not timestamp(value["validUntil"]))
        or (type(value["reset"]) is not bool)
        or (type(value["samplingPaused"]) is not bool)
    ):
        raise ValueError("Invalid WG session receipt")
    frame = validate_page(value["page"])
    if frame["observedAt"] >= value["validUntil"] or (
        value["reset"]
        and (
            frame["events"]
            or frame["more"]
            or frame["fromCursor"] != frame["throughCursor"]
        )
    ):
        raise ValueError("Inconsistent WG session receipt")
    if len(json.dumps(value).encode()) > 16384:
        raise ValueError("Oversized WG session receipt")
    return value
