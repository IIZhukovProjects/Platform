from types import SimpleNamespace
import pytest
from platform_backend.infrastructure.vps import endpoints


def test_resolver_uses_injected_credentials_and_closes_all_relays(monkeypatch):
    created = []

    class Relay:
        def __init__(self, client, target):
            self.client, self.target, self.closed = client, target, False
            self.server = SimpleNamespace(server_address=("127.0.0.1", 49001))
            created.append(self)

        def active(self):
            return not self.closed

        def close(self):
            self.closed = True

    monkeypatch.setattr(endpoints, "Tunnel", Relay)
    lookups = []

    def lookup(url):
        lookups.append(url)
        return {"expected_fingerprint": "SHA256:pin"}, "/private-state"

    def connect(credentials, state):
        assert (
            credentials == {"expected_fingerprint": "SHA256:pin"}
            and state == "/private-state"
        )
        return object(), "SHA256:pin"

    resolver = endpoints.AgentEndpointResolver(lookup, enabled=True, connector=connect)
    with endpoints.resolver_scope(resolver):
        assert endpoints.fallback_enabled()
        assert (
            endpoints.resolve_agent_endpoint("http://10.77.0.3:1111")
            == "http://127.0.0.1:49001"
        )
        endpoints.resolve_agent_endpoint("http://10.77.0.3:1111")
        assert len(lookups) == 1
    assert not endpoints.fallback_enabled()
    resolver.close()
    assert created[0].closed
    with pytest.raises(RuntimeError, match="closed"):
        resolver.resolve("http://10.77.0.3:1111")


def test_resolver_rejects_external_shape_before_credential_lookup():
    resolver = endpoints.AgentEndpointResolver(
        lambda _: pytest.fail("Lookup should not run"), enabled=True
    )
    for url in ["https://host", "http://user:pass@host", "http://host?token=x"]:
        with pytest.raises(ValueError):
            resolver.resolve(url)
