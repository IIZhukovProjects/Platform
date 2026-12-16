"""Private provisioning for the agent's write-only trace export targets."""

import re
from ipaddress import IPv4Address
from time import time
from typing import Annotated

from fastapi import Depends, HTTPException, Query
from pydantic import BaseModel, Field, SecretStr

from ..infrastructure.tracing import TraceTarget


class Destination(BaseModel):
    host: IPv4Address
    port: int = Field(ge=1, le=65535)
    token: SecretStr
    expires: int


class TraceDestinations:
    def __init__(self):
        self.targets = ()

    def __call__(self):
        return self.targets

    def expires(self):
        return min((target.expires for target in self.targets), default=0)

    def install(self, app, auth, settings):
        from ..modules.host_metrics import HostMetrics

        sampler = HostMetrics(app.state.token_state)

        @app.get("/v1/telemetry/host", dependencies=[Depends(auth)])
        def host_metrics(
            persistent_filesystems: bool = Query(False, alias="persistentFilesystems"),
        ):
            return sampler.snapshot(persistent_filesystems=persistent_filesystems)

        @app.put(
            "/v1/telemetry/traces",
            dependencies=[Depends(auth)],
            include_in_schema=False,
        )
        def configure(destinations: Annotated[list[Destination], Field(max_length=2)]):
            for item in destinations:
                key = item.token.get_secret_value()
                if (
                    not re.fullmatch(
                        r"v1\.[0-9a-f]{40}\.[0-9]{1,12}\.[0-9a-f]{64}", key
                    )
                    or item.host not in settings.wg_network
                    or item.host
                    in (
                        settings.wg_network.network_address,
                        settings.wg_network.broadcast_address,
                    )
                    or not time() < item.expires <= time() + 7200
                    or int(key.split(".")[2]) != item.expires
                ):
                    raise HTTPException(400, "Invalid trace destination")
            self.targets = tuple(
                TraceTarget(
                    str(item.host),
                    item.port,
                    item.token.get_secret_value(),
                    item.expires,
                )
                for item in destinations
            )
            return {"expiresAt": self.expires()}
