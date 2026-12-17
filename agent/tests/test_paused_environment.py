import pytest

from agent.src.tasks.delivery.paused_environment import rebase


def test_frozen_password_path_query_and_other_secrets_unchanged():
    request = {
        "sourceVpsId": "one",
        "targetVpsId": "two",
        "sourceIp": "10.77.0.1",
        "targetIp": "10.77.0.2",
        "variables": {
            "DATABASE_URL": [
                {
                    "old": {"host": "10.77.0.1", "port": 5432},
                    "new": {"host": "10.77.0.2", "port": 15432},
                }
            ]
        },
    }
    frozen = [
        "DATABASE_URL=postgresql://u:p%40ss@10.77.0.1:5432/db?sslmode=disable#keep",
        "SECRET=10.77.0.1:5432",
        "OTEL_RESOURCE_ATTRIBUTES=platform.vps.id=one,host.name=10.77.0.1,service.name=one",
        "OTEL_EXPORTER_OTLP_ENDPOINT=http://10.77.0.3:4318",
    ]
    updated = rebase(frozen, request)
    assert (
        updated[0]
        == "DATABASE_URL=postgresql://u:p%40ss@10.77.0.2:15432/db?sslmode=disable#keep"
    )
    assert updated[1] == frozen[1]
    assert (
        updated[2]
        == "OTEL_RESOURCE_ATTRIBUTES=platform.vps.id=two,host.name=10.77.0.2,service.name=one"
    )
    assert updated[3] == frozen[3]
    assert rebase(updated, request) == updated


def test_stale_authority_and_unmigrated_telemetry_refused():
    request = {
        "sourceVpsId": "one",
        "targetVpsId": "two",
        "sourceIp": "10.77.0.1",
        "targetIp": "10.77.0.2",
        "variables": {
            "KV_URL": [
                {
                    "old": {"host": "10.77.0.1", "port": 6379},
                    "new": {"host": "10.77.0.2", "port": 16379},
                }
            ]
        },
    }
    with pytest.raises(ValueError):
        rebase(["KV_URL=redis://u:p@10.77.0.10:6379/0"], request)
    with pytest.raises(ValueError):
        rebase(["OTEL_EXPORTER_OTLP_ENDPOINT=http://10.77.0.1:4318"], request)
