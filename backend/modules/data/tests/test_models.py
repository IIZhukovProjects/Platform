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

def test_both_resource_variants_share_contract():
    assert models.DataResource.model_validate(FIXTURES['S3ResourceExample']).kind == 's3-bucket'

def test_provider_config_matches_kind():
    source = deepcopy(FIXTURES['DataConnection'])
    source['kind'] = 's3'
    with pytest.raises(ValidationError):
        models.DataConnection.model_validate(source)
