from copy import deepcopy
'Canonical domain examples and strict model contracts.'
import json
from pathlib import Path
import pytest
from pydantic import ValidationError
from .. import models
FIXTURES = json.loads(Path(__file__).with_name('examples.json').read_text())

@pytest.mark.parametrize('name', FIXTURES)
def test_complete_example_roundtrip(name):
    assert getattr(models, name).model_validate(FIXTURES[name]).model_dump(mode='json') == FIXTURES[name]

@pytest.mark.parametrize('name', FIXTURES)
def test_unknown_entity_field_rejected(name):
    with pytest.raises(ValidationError):
        getattr(models, name).model_validate({**FIXTURES[name], 'rawSecretValue': 'forbidden'})

def test_all_models_export_json_schema():
    for name in FIXTURES:
        assert getattr(models, name).model_json_schema()['additionalProperties'] is False

@pytest.mark.parametrize('name,field,value', [('Vps', 'availability', 'green')])
def test_invalid_status(name, field, value):
    with pytest.raises(ValidationError):
        getattr(models, name).model_validate({**FIXTURES[name], field: value})

def test_negative_capacity_rejected():
    source = deepcopy(FIXTURES['Vps'])
    source['capacity']['memoryBytes'] = -1
    with pytest.raises(ValidationError):
        models.Vps.model_validate(source)
