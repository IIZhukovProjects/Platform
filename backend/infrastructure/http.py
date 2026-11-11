"""Shared synchronous HTTP connection defaults; no agent routes or retries."""
import httpx


def create_http_client(*, headers=None, timeout=30, connect_timeout=3, trust_env=False):
    return httpx.Client(
        headers=headers,
        timeout=httpx.Timeout(timeout, connect=connect_timeout),
        trust_env=trust_env,
    )
