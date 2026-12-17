"""Observe typed VPN controller receipts on an independent queue lane."""

import json
import time

from platform_backend.infrastructure.execution import ReceiptWaitExpired, checkpoint
from platform_backend.modules.network.egress_repository import EgressRepository


def reconcile(store, job, *, timeout=300, pause=time.sleep):
    request = json.loads(job["input"])
    expected, generation = request["revision"], request["ownerGeneration"]
    required = set(request["requiredNodes"])
    deadline = time.monotonic() + timeout
    while True:
        checkpoint()
        with EgressRepository(store.engine).transaction() as records:
            revision, raw = records.config()
            if revision > expected:
                return {
                    "desiredRevision": expected,
                    "applied": False,
                    "supersededBy": revision,
                }
            if revision == expected and raw["ownerGeneration"] == generation:
                now = time.time()
                observed = {
                    node["vpsId"]
                    for node in records.nodes()
                    if node["revision"] == expected
                    and node["generation"] == generation
                    and (node["validUntil"] > now or node["state"] == "retired")
                }
                if required <= observed:
                    return {
                        "desiredRevision": expected,
                        "applied": True,
                        "acknowledgedNodes": sorted(required),
                    }
        if time.monotonic() >= deadline:
            raise ReceiptWaitExpired("VPN controller receipts are incomplete")
        pause(min(1, max(0, deadline - time.monotonic())))
