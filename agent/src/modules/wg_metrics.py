"""Keyless WireGuard counters. Never call `wg show dump` (it includes secrets)."""

import math

MAX_COUNTER = 2**64 - 1
FIELDS = {
    "protocol",
    "counterEpoch",
    "observedAt",
    "peers",
    "recentHandshakePeers",
    "latestHandshakeAt",
    "uploadBytes",
    "downloadBytes",
}


def validate_sample(value):
    if (
        not isinstance(value, dict)
        or set(value) != FIELDS
        or value["protocol"] != "wireguard-metrics-v1"
    ):
        raise ValueError("Invalid WireGuard metric fields")
    epoch = value["counterEpoch"]
    if (
        not isinstance(epoch, str)
        or len(epoch) != 32
        or any(c not in "0123456789abcdef" for c in epoch)
    ):
        raise ValueError("Invalid counter epoch")
    now = value["observedAt"]
    latest = value["latestHandshakeAt"]
    if type(now) not in (int, float) or not math.isfinite(now) or now <= 0:
        raise ValueError("Invalid observation time")
    for name in ("peers", "recentHandshakePeers", "uploadBytes", "downloadBytes"):
        if type(value[name]) is not int or not 0 <= value[name] <= MAX_COUNTER:
            raise ValueError("Invalid WireGuard counter")
    if value["recentHandshakePeers"] > value["peers"]:
        raise ValueError("Handshake count exceeds peers")
    if latest is not None and (type(latest) is not int or not 0 < latest <= now + 2):
        raise ValueError("Invalid handshake time")
    if (
        latest is None
        and value["recentHandshakePeers"] != 0
        or latest is not None
        and bool(value["recentHandshakePeers"]) != (now - latest <= 180)
    ):
        raise ValueError("Inconsistent handshake count")
    return value
