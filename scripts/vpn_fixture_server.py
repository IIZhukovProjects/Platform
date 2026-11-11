"""Isolated Linux E2E fixture. Synthetic users/agents and temporary SQLite only."""

import base64
import os
import subprocess
import sys
from dataclasses import replace

import uvicorn

from mock.app import create_app


def main():
    app = create_app(delay=0)
    runtime = app.state.mock_runtime
    endpoint = os.environ["PLATFORM_VPN_ENDPOINT"]
    app.state.network_access.settings = replace(runtime.settings, vpn_endpoint=endpoint)
    env = {
        **os.environ,
        "DATABASE_URL": str(runtime.store.engine.url),
        "PLATFORM_STATE_DIR": runtime.directory.name,
        "PLATFORM_ENCRYPTION_KEY": base64.urlsafe_b64encode(
            runtime.store.cipher._signing_key + runtime.store.cipher._encryption_key
        ).decode(),
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "platform_vpn_gateway.main"], env=env
    )

    @app.post("/__mock__/vpn/kill-gateway", include_in_schema=False)
    def kill_gateway():
        process.kill()
        process.wait(timeout=5)
        return {"stopped": True}

    try:
        # Tests deliberately verify that forged forwarded headers do not authenticate a peer.
        uvicorn.run(app, host="0.0.0.0", port=8000, proxy_headers=False)
    finally:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


if __name__ == "__main__":
    main()
