"""Catalog ownership, one-to-one repositories and shared service definitions."""

import pytest

from platform_backend.common.errors import ResourceNotFound

from platform_backend.modules.projects import models
from platform_backend.modules.projects.service import ProjectCatalog
from .test_models import FIXTURES


def catalog(**overrides):
    values = {
        name: [getattr(models, model)(**FIXTURES[model])]
        for name, model in (
            ("projects", "Project"),
            ("applications", "Application"),
            ("environments", "Environment"),
            ("services", "Service"),
            ("repositories", "Repository"),
        )
    }
    values.update(overrides)
    return ProjectCatalog(**values)


def test_empty_project():
    empty = catalog(applications=[], repositories=[], environments=[], services=[])
    assert empty.project_applications("prj_lectify") == []
    assert empty.project_repositories("prj_lectify") == []


def test_multiple_repositories_and_applications_in_project():
    repository = models.Repository(**{**FIXTURES["Repository"], "id": "repo_frontend"})
    application = models.Application(
        **{
            **FIXTURES["Application"],
            "id": "app_frontend",
            "repositoryId": repository.id,
        }
    )
    result = catalog(
        repositories=[models.Repository(**FIXTURES["Repository"]), repository],
        applications=[models.Application(**FIXTURES["Application"]), application],
    )
    assert len(result.project_repositories("prj_lectify")) == 2


def test_environments_share_application_services_including_manual():
    prod = models.Environment(**FIXTURES["Environment"])
    test = models.Environment(
        **{**FIXTURES["Environment"], "id": "env_test", "kind": "test"}
    )
    manual = models.Service(
        **{
            **FIXTURES["Service"],
            "id": "svc_manual",
            "key": "manual",
            "source": "manual",
            "manifestPath": None,
        }
    )
    result = catalog(
        environments=[prod, test],
        services=[models.Service(**FIXTURES["Service"]), manual],
    )
    assert result.environment_services(prod.id) == result.environment_services(test.id)
    assert result.environment_services(prod.id)[1] is manual


def test_repository_cannot_be_shared_by_applications():
    first = models.Application(**FIXTURES["Application"])
    with pytest.raises(ValueError, match="only one application"):
        catalog(applications=[first, first.model_copy(update={"id": "app_other"})])


@pytest.mark.parametrize(
    "entity,field",
    [
        ("applications", "projectId"),
        ("applications", "repositoryId"),
        ("environments", "applicationId"),
        ("services", "applicationId"),
    ],
)
def test_orphan_entities_rejected(entity, field):
    model = {
        "applications": "Application",
        "environments": "Environment",
        "services": "Service",
    }[entity]
    with pytest.raises(ValueError):
        catalog(
            **{
                entity: [
                    getattr(models, model)(**{**FIXTURES[model], field: "missing"})
                ]
            }
        )


@pytest.mark.parametrize(
    "entity,model", [("environments", "Environment"), ("services", "Service")]
)
def test_duplicate_environment_kind_and_service_key_rejected(entity, model):
    first = getattr(models, model)(**FIXTURES[model])
    with pytest.raises(ValueError, match="Duplicate"):
        catalog(**{entity: [first, first.model_copy(update={"id": "another"})]})


def test_cross_project_service_hidden():
    other = models.Project(**{**FIXTURES["Project"], "id": "prj_other"})
    result = catalog(projects=[models.Project(**FIXTURES["Project"]), other])
    with pytest.raises(ResourceNotFound):
        result.project_service(other.id, "svc_api")
