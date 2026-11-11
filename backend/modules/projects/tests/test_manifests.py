import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.projects.manifests import ManifestScanner


@pytest.mark.parametrize(
    "content",
    [
        b"service: {name: api, name: duplicate}",
        b"service: {name: 123}",
        b"service: {name: api, description: []}",
        b"wrong: true",
        b"service: [broken",
        b"service: &s {name: api}\ncopy: *s",
        b"service: {name: api, date: 2026-01-01}",
        b"x" * 65537,
    ],
)
def test_invalid_manifest_rejected(content):
    with pytest.raises(DomainError):
        ManifestScanner().scan({"service.yaml": content})


def test_empty_placeholder_and_opaque_configuration():
    resources, warnings = ManifestScanner().scan(
        {
            "empty/service.yaml": b"# TODO",
            "service.yaml": b"service: {name: api, postgres: {enabled: true}}",
            "deploy.yaml": b"ignored",
        }
    )
    services = resources["services"]
    assert len(services) == 1 and len(warnings) == 1
    assert services[0].definition["service"]["postgres"]["enabled"] is True


def test_duplicate_keys_across_manifests_rejected():
    with pytest.raises(DomainError, match="Duplicate service key"):
        ManifestScanner().scan(
            {
                "one/service.yaml": b"service: {name: api}",
                "two/service.yaml": b"service: {name: api}",
            }
        )


def test_scanner_accepts_other_resource_types_without_service_assumptions():
    from platform_backend.common.models import Model
    from platform_backend.modules.projects.manifests import ServiceManifest

    class Deployment(Model):
        target: str

    class DeployManifest:
        filename = "deploy.yaml"
        resource_type = "deployments"

        def parse(self, path, content):
            return Deployment(target=content.decode())

        def validate(self, resources):
            assert all(isinstance(item, Deployment) for item in resources)

    resources, warnings = ManifestScanner([ServiceManifest(), DeployManifest()]).scan(
        {
            "service.yaml": b"service: {name: api}",
            "deploy.yaml": b"test-target",
        }
    )
    assert resources["services"][0].key == "api"
    assert resources["deployments"][0].target == "test-target"
