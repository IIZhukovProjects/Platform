"""Source DNS must stay absent for its original cache interval."""

from platform_backend.modules.vps import migration_dns, migration_platform
from platform_backend.modules.vps.migration_platform import PlatformInstallationMigrationProvider


def test_platform_cutover_waits_original_ttl_and_resets_after_source_reappears(monkeypatch):
    now = [1000.0]
    current = {"addresses": ["192.0.2.2"], "ttl": 30}
    monkeypatch.setattr(migration_platform.time, "time", lambda: now[0])
    monkeypatch.setattr(migration_dns, "public_records", lambda _: current)
    provider = PlatformInstallationMigrationProvider(None, None, lambda _: None)
    parent = {"targetVpsId": "target"}
    desired = {"nodes": [{"vpsId": "target", "bindAddress": "192.0.2.2"}], "routes": [{"hostname": "app.example.org"}]}
    old = {"bindAddress": "192.0.2.1"}
    saved = {"dnsBaseline": {"app.example.org": {"addresses": ["192.0.2.1"], "ttl": 3600}}}
    step = {}
    assert not provider.edge_dns_drained(parent, step, saved, desired, old)
    now[0] += 3599
    assert not provider.edge_dns_drained(parent, step, saved, desired, old)
    current["addresses"].append("192.0.2.1")
    assert not provider.edge_dns_drained(parent, step, saved, desired, old)
    assert "dnsVerifiedAt" not in saved
    current["addresses"].remove("192.0.2.1")
    assert not provider.edge_dns_drained(parent, step, saved, desired, old)
    now[0] += 3600
    assert provider.edge_dns_drained(parent, step, saved, desired, old)
