from platform_backend.modules.vps.migration_platform import api_reference_transform, backend_transform
from platform_backend.modules.observability.models import MonitoringConfiguration
from platform_backend.common.errors import DomainError
import pytest


def test_api_ref_adoption_preserves_pause_secretref_and_other_settings():
    original = MonitoringConfiguration(zoneId="obs_fixture", vpsId="vps_monitor", generation=4,
        platformApiVpsIds=["vps_source", "vps_other", "vps_target"],
        telegramEnabled=False, telegramConfigured=True, telegramRevision=3,
        telegramAppliedRevision=3, telegramSiteRevisions={"vps_monitor": 3},
        telegramTokenSecretRef="sec_" + "a" * 32, telegramSecretVersion=7,
        hostCollectorGeneration=2)
    result = api_reference_transform(original, "vps_source", "vps_target")
    assert result.platformApiVpsIds == ["vps_target", "vps_other"]
    assert result.generation == 5
    assert result.hostCollectorGeneration is None
    assert all(value == getattr(result, key) for key, value in original.model_dump().items() if key.startswith("telegram"))
    assert original.platformApiVpsIds == ["vps_source", "vps_other", "vps_target"]
    assert api_reference_transform(result, "vps_source", "vps_target") == result


def test_public_backend_transform_changes_only_owning_known_platform_endpoints():
    def backend(identity, project):
        return {"id": identity, "projectId": project, "replicas": [{"id": "source-" + identity, "vpsId": "source", "port": 8080}]}
    original = {"backends": [backend("platform-ui", "platform"), backend("platform-ui", "other"), backend("grafana", "platform")]}
    result = backend_transform(original, "source", "target", {"platform"})
    assert result["backends"][0]["replicas"][0]["vpsId"] == "target"
    assert result["backends"][1:] == original["backends"][1:]
    assert original["backends"][0]["replicas"][0]["vpsId"] == "source"
    result["backends"][0]["replicas"].append({"id": "new-source", "vpsId": "source", "port": 8080})
    with pytest.raises(DomainError, match="already owns"):
        backend_transform(result, "source", "target", {"platform"})
