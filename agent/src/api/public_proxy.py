"""Read-only public proxy health over the same authenticated WireGuard API."""

import json
import re
import time

from fastapi import Depends, HTTPException


def install_routes(app, auth, runtime):
    @app.get(
        "/v1/public-proxy/{pool_id}/status",
        dependencies=[Depends(auth)],
        tags=["public proxy"],
    )
    def status(pool_id: str):
        if not re.fullmatch(r"edge_[a-f0-9]{32}", pool_id):
            raise HTTPException(422, "Invalid proxy pool")
        from ..modules.public_proxy import PublicProxy

        root = runtime.root / "instances" / ("edge-" + pool_id)
        if not (root / "public-proxy" / "applied.json").exists():
            return {
                "state": "absent",
                "revision": None,
                "checkedAt": time.time(),
                "errorCode": None,
            }
        manager = PublicProxy(runtime, root)
        current = manager.current()
        response = {
            "state": "stopped",
            "revision": current.get("revision"),
            "checkedAt": time.time(),
            "errorCode": None,
        }
        if current.get("disabled"):
            return response
        try:
            record = json.loads(
                runtime.run(["docker", "inspect", manager.name(pool_id)], timeout=5)
            )[0]
            if record["State"]["Running"]:
                actual = (
                    runtime.run(
                        [
                            "docker",
                            "exec",
                            manager.name(pool_id),
                            "wget",
                            "-qO-",
                            "http://127.0.0.1:18081/",
                        ],
                        timeout=3,
                    )
                    .decode()
                    .strip()
                )
                response["state"] = (
                    "running" if actual == current.get("digest") else "degraded"
                )
                if response["state"] == "degraded":
                    response["errorCode"] = "PUBLIC_PROXY_VERSION_MISMATCH"
                try:
                    response["metrics"] = manager.counters(pool_id)
                except (RuntimeError, ValueError, IndexError):
                    pass  # An older Nginx configuration remains valid without metrics.
        except RuntimeError:
            response.update(state="unavailable", errorCode="PUBLIC_PROXY_PROBE_FAILED")
        return response
