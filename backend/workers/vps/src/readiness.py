"""Readiness polling for VPS installation and upgrade jobs."""
import httpx


class AgentReadinessError(RuntimeError):
    pass


def await_identity(read, expected_version="0.2.3", timeout=90):
    """Wait for HTTP readiness after systemd accepted a start; never rerun installer."""
    import time

    deadline = time.monotonic() + timeout
    while True:
        try:
            identity = read()
        except httpx.TransportError:
            if time.monotonic() >= deadline:
                raise AgentReadinessError(
                    "Installed agent HTTP readiness was not confirmed"
                ) from None
            time.sleep(0.5)
            continue
        if identity.get("version") != expected_version or not identity.get("identity"):
            raise AgentReadinessError(
                "Installed agent identity/version was not confirmed"
            )
        return identity
