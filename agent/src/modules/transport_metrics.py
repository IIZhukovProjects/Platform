"""Bounded public TUN/probe telemetry, never endpoints, credentials or payloads."""

import math
import re

COUNTERS = {
    "receivedBytes",
    "sentBytes",
    "receiveErrors",
    "transmitErrors",
    "receiveDrops",
    "transmitDrops",
}


def validate_metrics(value, checked):
    if (
        not isinstance(value, dict)
        or set(value) != COUNTERS | {"protocol", "counterEpoch", "observedAt", "probes"}
        or value["protocol"] != "transport-metrics-v1"
        or not isinstance(value["counterEpoch"], str)
        or not re.fullmatch("[a-f0-9]{32}", value["counterEpoch"])
        or any(
            type(value[k]) is not int or not 0 <= value[k] <= 2**64 - 1
            for k in COUNTERS
        )
        or type(value["observedAt"]) not in (int, float)
        or not math.isfinite(value["observedAt"])
        or type(checked) not in (int, float)
        or not math.isfinite(checked)
        or not 0 < value["observedAt"]
        or not checked - 10 <= value["observedAt"] <= checked + 2
        or not isinstance(value["probes"], dict)
        or set(value["probes"]) != {"ipv4", "ipv6"}
    ):
        raise ValueError("Invalid transport metric frame")
    for probe in value["probes"].values():
        if (
            not isinstance(probe, dict)
            or set(probe) != {"sent", "received", "rttMinMs", "rttAvgMs", "rttMaxMs"}
            or type(probe["sent"]) is not int
            or probe["sent"] != 3
            or type(probe["received"]) is not int
            or not 1 <= probe["received"] <= probe["sent"]
            or any(
                type(probe[k]) not in (int, float)
                or not math.isfinite(probe[k])
                or not 0 <= probe[k] <= 60000
                for k in ("rttMinMs", "rttAvgMs", "rttMaxMs")
            )
            or not probe["rttMinMs"] <= probe["rttAvgMs"] <= probe["rttMaxMs"]
        ):
            raise ValueError("Invalid inner transport probe metrics")
    return value
