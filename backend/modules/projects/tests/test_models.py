"""Project catalog model contracts."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from platform_backend.modules.projects import models

FIXTURES = json.loads(Path(__file__).with_name("examples.json").read_text())


@pytest.mark.parametrize("name", FIXTURES)
def test_complete_example_roundtrip(name):
    assert (
        getattr(models, name).model_validate(FIXTURES[name]).model_dump(mode="json")
        == FIXTURES[name]
    )


@pytest.mark.parametrize("name", FIXTURES)
def test_unknown_entity_field_rejected(name):
    with pytest.raises(ValidationError):
        getattr(models, name).model_validate(
            {**FIXTURES[name], "rawSecretValue": "forbidden"}
        )


@pytest.mark.parametrize("kind", ["test", "prod"])
def test_environment_kind(kind):
    assert models.Environment(**{**FIXTURES["Environment"], "kind": kind}).kind == kind


def test_unknown_environment_kind_rejected():
    with pytest.raises(ValidationError):
        models.Environment(**{**FIXTURES["Environment"], "kind": "staging"})


def test_service_origins():
    manual = {**FIXTURES["Service"], "source": "manual", "manifestPath": None}
    assert models.Service(**manual).source == "manual"
    with pytest.raises(ValidationError):
        models.Service(**{**manual, "manifestPath": "service.yaml"})
    with pytest.raises(ValidationError):
        models.Service(**{**FIXTURES["Service"], "manifestPath": None})


def test_naive_datetime_rejected():
    with pytest.raises(ValidationError):
        models.Project(**{**FIXTURES["Project"], "createdAt": "2026-11-03T00:00:00"})


@pytest.mark.parametrize(
    "name,field",
    [
        ("Project", "applicationIds"),
        ("Application", "lastDeploymentId"),
        ("Application", "health"),
        ("Environment", "metrics"),
        ("Environment", "resourceBindingIds"),
        ("Environment", "serviceStates"),
    ],
)
def test_infrastructure_and_duplicated_links_removed(name, field):
    assert field not in getattr(models, name).model_fields
