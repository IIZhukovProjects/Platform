"""Serialize software upgrades with live requests and native configure."""

import fcntl
import os
from contextlib import contextmanager

from starlette.responses import JSONResponse

LOCK_NAME = "software-writers.lock"
PENDING_NAME = "software-promotion.pending"
CAPABILITY = "software-upgrade-writer-gate-v2"
READINESS_PATHS = frozenset({"/healthz", "/v1/identity", "/v1/data/capabilities"})


@contextmanager
def shared_software_gate(root):
    fd = os.open(root / LOCK_NAME, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            pending = root / PENDING_NAME
            yield not (pending.exists() or pending.is_symlink())
    finally:
        os.close(fd)


class SoftwareWriterGate:
    def __init__(self, app, root):
        self.app = app
        self.root = root

    async def __call__(self, scope, receive, send):
        kind = scope["type"]
        if kind not in ("http", "websocket") or (
            kind == "http"
            and scope["method"] == "GET"
            and scope["path"] in READINESS_PATHS
        ):
            await self.app(scope, receive, send)
            return
        with shared_software_gate(self.root) as admitted:
            if admitted:
                await self.app(scope, receive, send)
            elif kind == "websocket":
                await send({"type": "websocket.close", "code": 1013})
            else:
                response = JSONResponse(
                    {"detail": "Agent software update in progress"}, status_code=503
                )
                await response(scope, receive, send)
