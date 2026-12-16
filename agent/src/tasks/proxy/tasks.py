"""Public proxy task coordination under the pool ownership lock."""

import fcntl
import re


def perform(runtime, root, action, payload):
    from ...modules.public_proxy import PublicProxy

    pool_id = payload.get("poolId", "")
    if not re.fullmatch(r"edge_[a-f0-9]{32}", pool_id):
        raise ValueError("Invalid public proxy pool")
    proxy_root = runtime.root / "instances" / ("edge-" + pool_id)
    proxy_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    manager = PublicProxy(runtime, proxy_root)
    with open(proxy_root / "public.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return (
            manager.apply(payload)
            if action == "public-proxy"
            else manager.certificate(payload)
        )
