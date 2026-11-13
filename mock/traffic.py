"""Public proxy jobs over production domain/API; never starts nginx or ACME."""

import json
import time

from platform_backend.modules.identity.service import Principal
from platform_backend.modules.traffic.repository import TrafficRepository


def install(runtime):
    repository = TrafficRepository(runtime.store)

    def apply(job):
        request = json.loads(job["input"])
        record = repository.assignment(job["host_id"])
        if not record or record["job_id"] != job["id"]:
            return {"superseded": True}
        repository.acknowledge(job["host_id"], job["id"], request["revision"])
        if not request["enabled"]:
            repository.release(job["host_id"], job["id"])
        return {"revision": request["revision"], "ready": True, "synthetic": True}

    def certificate(job):
        request = json.loads(job["input"])
        pool = repository.one(request["poolId"])
        issued = []
        for route in pool.spec.routes:
            if route.tls == "automatic" and route.hostname not in issued:
                repository.save_certificate(
                    pool.id,
                    route.hostname,
                    {
                        "fullchain": "synthetic certificate",
                        "privateKey": "synthetic key",
                    },
                    time.time() + 90 * 86400,
                )
                issued.append(route.hostname)
        repository.retry(pool.id, Principal("service:control", True))
        return {"issued": issued, "synthetic": True}

    def observe(job):
        request = json.loads(job["input"])
        value = {"state": "running", "checkedAt": time.time(), "errorCode": None}
        repository.record_observation(job["host_id"], request["poolId"], value)
        return value

    runtime.handlers.update(
        {
            "traffic.observe": observe,
            "traffic.apply": apply,
            "traffic.certificates": certificate,
        }
    )
