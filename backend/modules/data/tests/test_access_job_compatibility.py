"""Parser-only baseline accepts future jobs without changing legacy JSON shape."""

import json
import time
from copy import deepcopy
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError, create_model
from sqlalchemy import insert, update

from platform_backend.common.models import Model
from platform_backend.modules.data.catalog import AccessJob
from platform_backend.modules.data.repository import DataRepository, clusters, resources, jobs
from platform_backend.modules.vps.tests.support import store


def example(**changes):
    return AccessJob(id='compat-job', actorId='actor', resourceId='resource',
        action='keys.mutate', write=True, status='queued', requestedAt=datetime.now(UTC), **changes)


def test_legacy_json_shape_is_unchanged_but_prebaseline_parser_rejects_future_marker():
    legacy = example().model_dump(mode='json')
    assert 'requiredPermission' not in legacy
    old_model = create_model('PreCompatibilityAccessJob', __base__=Model,
        **{name: (field.annotation, deepcopy(field)) for name, field in AccessJob.model_fields.items()
           if name != 'requiredPermission'})
    assert old_model.model_validate(legacy).model_dump(mode='json') == legacy
    future = example(requiredPermission='data.content.delete').model_dump(mode='json')
    with pytest.raises(ValidationError):
        old_model.model_validate(future)
    assert AccessJob.model_validate(future).model_dump(mode='json') == future
    for unsupported in ('data.content.read', 'anything', True):
        with pytest.raises(ValidationError):
            AccessJob.model_validate({**future, 'requiredPermission': unsupported})


def test_parser_baseline_preserves_future_marker_through_unchanged_queue_claim_finish_cleanup(store):
    repository = DataRepository(store.engine)
    job = example(requiredPermission='data.content.delete')
    with repository.transaction() as records:
        # Queue-only compatibility: catalog payloads are never read by these
        # unchanged methods, so no Phase2 service/fixture dependency is needed.
        records.connection.execute(insert(clusters).values(id='cluster', payload='{}'))
        records.connection.execute(insert(resources).values(id='resource', cluster_id='cluster', payload='{}'))
        records.enqueue(job, 'opaque-immutable-request', 'compat-key', 'compat-digest')
    claim = repository.claim('compat-worker')
    assert AccessJob.model_validate_json(claim['payload']).requiredPermission == 'data.content.delete'
    assert repository.finish(claim, 'succeeded', result='opaque-result')
    with repository.transaction() as records:
        current = records.job(job.id)
        assert current.requiredPermission == 'data.content.delete' and current.resultAvailable
        records.connection.execute(update(jobs).where(jobs.c.id == job.id).values(expires=time.time()-1))
    repository.cleanup()
    with repository.transaction() as records:
        current, row = records.job(job.id), records.job_row(job.id)
        assert current.requiredPermission == 'data.content.delete' and not current.resultAvailable
        assert row['result'] is None and row['input'] is None
        assert json.loads(row['payload'])['requiredPermission'] == 'data.content.delete'
