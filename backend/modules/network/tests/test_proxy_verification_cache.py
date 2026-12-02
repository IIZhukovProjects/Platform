"""Public key reuse must never cache authorization or private signing material."""
from concurrent.futures import ThreadPoolExecutor
import json

import pytest
from sqlalchemy import update

from platform_backend.common.errors import DomainError
from platform_backend.modules.secrets.catalog import Availability
from platform_backend.modules.secrets.protected_credentials import internal_credentials
from .test_egress_discovery import system


def trace_derivation(system,monkeypatch):
    original=system.service.proxy_signing_key;reads=[]
    def derive(proxy):
        reads.append((proxy.signingSecretRef,proxy.signingSecretVersion))
        return original(proxy)
    monkeypatch.setattr(system.service,'proxy_signing_key',derive)
    return reads


def test_concurrent_controller_reads_derive_public_key_once(system,monkeypatch):
    workload,_=system.identity('ru1','svc-vpn');reads=trace_derivation(system,monkeypatch)
    with ThreadPoolExecutor(max_workers=5) as pool:
        results=list(pool.map(lambda _:system.service.controller_configuration(workload),range(5)))
    assert len(reads)==1 # Both fixture proxies reference the same immutable version.
    assert all(value['verificationKeys']==results[0]['verificationKeys'] for value in results)
    assert system.key not in json.dumps(list(system.service._verification_keys.values()))
    assert all('PUBLIC KEY' in value and 'PRIVATE KEY' not in value for value in system.service._verification_keys.values())


@pytest.mark.parametrize('change',['archived','rebound','superseded','purpose'])
def test_cached_public_key_still_requires_current_credential_metadata(system,monkeypatch,change):
    workload,_=system.identity('ru1','svc-vpn');reads=trace_derivation(system,monkeypatch)
    first=system.service.controller_configuration(workload);assert first['verificationKeys'] and len(reads)==1
    reference=system.config['proxies'][0]['signingSecretRef']
    # Controlled corrupt/revoked metadata fixture, not a bypass of the protected
    # secret mutation API. Readers must fail closed even after warming a cache.
    with system.service.secrets.repository.transaction() as records:
        secret=records.one(reference)
        if change=='archived':records.save(secret.model_copy(update={'status':'archived'}))
        elif change=='rebound':records.save(secret.model_copy(update={'bindings':[Availability(projectId='project')]}))
        elif change=='superseded':records.save(secret.model_copy(update={'currentVersion':secret.currentVersion+1}))
        else:records.connection.execute(update(internal_credentials).where(internal_credentials.c.secret_id==reference).values(purpose='another-internal-purpose'))
    with pytest.raises(DomainError):system.service.controller_configuration(workload)
    assert len(reads)==1 # No private read on a cache hit; metadata denial still wins.
