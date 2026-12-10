import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from .test_documentation import context


def test_reader_batches_navigation_and_content_and_rechecks_access(context, monkeypatch):
    app, runtime, service, source = context
    calls = []
    original = service.storage.get
    monkeypatch.setattr(service.storage, 'get', lambda key: (calls.append(key), original(key))[1])
    actor = Principal('admin', True)
    first = service.reader(actor, source.id)
    assert first['page']['id'] == 'overview'
    assert 'Lectify' in first['page']['html']
    assert 'objects' not in first['build']
    assert 'objects' not in first['requestedBuild']
    assert service.reader(actor, source.id)['page'] == first['page']
    assert len(calls) == 1
    with pytest.raises(DomainError) as error:
        service.reader(Principal('revoked', False), source.id)
    assert error.value.code == 'forbidden' and len(calls) == 1
    second_id = first['build']['navigation'][1]['children'][0]['id']
    second = service.reader(actor, source.id, second_id)
    assert second['page']['id'] == second_id and len(calls) == 2
    monkeypatch.setattr('platform_backend.modules.documentation.service.monotonic', lambda: float('inf'))
    service.reader(actor, source.id)
    assert len(calls) == 3


def test_document_cache_is_bounded_and_does_not_cache_failures(context, monkeypatch):
    service = context[2]
    calls = []
    def get(key):
        calls.append(key)
        if key == 'missing': raise ValueError('missing object')
        return b'x' * (2 * 1024 * 1024)
    monkeypatch.setattr(service.storage, 'get', get)
    for i in range(12): service._object(str(i))
    assert service._cache_size <= 16 * 1024 * 1024
    assert len(service._objects) <= 8
    for _ in range(2):
        with pytest.raises(ValueError): service._object('missing')
    assert calls.count('missing') == 2
