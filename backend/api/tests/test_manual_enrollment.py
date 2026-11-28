"""Script onboarding prepares authoritative enrollment without any remote effect."""
import hashlib,json,time
import pytest
from sqlalchemy import select,update
from platform_backend.api.tests.configuration_support import api,initial_configuration
from platform_backend.api.tests.agent_support import store
from platform_backend.modules.vps import repository,service as state
from platform_backend.modules.vps.enrollment import request_preparation
from platform_backend.modules.identity.permissions import Principal
from platform_backend.common.errors import DomainError
from platform_vps_worker import bootstrap,worker
from platform_vps_worker.mesh import keypair


def hub(store,initial_configuration):
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding,PublicFormat
    import base64
    public=base64.b64encode(X25519PrivateKey.from_private_bytes(base64.b64decode(initial_configuration['network']['privateKey'])).public_key().public_bytes(Encoding.Raw,PublicFormat.Raw)).decode()
    store.save_network(dict(mesh_cidr='10.77.0.0/24',mesh_hub_ip='10.77.0.1',mesh_hub_public_key=public,
        mesh_hub_public_host='192.0.2.1',hub_host={'id':'vps_one'},host_specs={'vps_one':initial_configuration}))


def register(api,store,*,mode='ssh-script',name='manual-exit',key='manual-registration'):
    body={'name':name,'ssh':{'host':'192.0.2.99','password':'private-test-password'},'labels':{'region':'DE','vpn.exit':'true'},'enrollmentMode':mode}
    response=api.post('/api/v1/vps',json=body,headers={'Idempotency-Key':key})
    assert response.status_code==202,response.text
    host=next(h for h in store.list_hosts() if h['name']==name)
    with store.engine.connect() as c:job=dict(c.execute(select(repository.jobs).where(repository.jobs.c.host_id==host['id'])).mappings().one())
    return host,job,body


def no_remote(monkeypatch):
    def forbidden(*args,**kwargs):pytest.fail('Preparation must never contact a VPS')
    monkeypatch.setattr(bootstrap,'_connect',forbidden)
    monkeypatch.setattr(bootstrap,'_http_apply',forbidden)
    monkeypatch.setattr('platform_backend.infrastructure.vps.client.AgentClient.request',forbidden)


def test_script_registration_prepares_private_export_without_ssh_or_ready_claim(api,store,initial_configuration,monkeypatch):
    hub(store,initial_configuration);no_remote(monkeypatch)
    host,job,body=register(api,store)
    assert job['kind']=='vps.enrollment.prepare'
    assert worker.once(store,'prepare',lane='control')
    final=store.get_job(job['id']);assert final['status']=='succeeded',final['error']
    result=json.loads(final['result']);assert result['phase']=='prepared' and result['agentVersion']==state.AGENT_VERSION
    current=store.host(host['id']);record=state.ensure_agent(store,host['id'])
    assert current['status']=='preparing' and record['observed_version'] is None and record['applied_generation']==0
    assert json.loads(current['public'])['agentUrl']=='http://'+host['mesh_ip']+':1111'
    assert 'private-test-password' not in final['input']+final['result']
    spec=store.decrypt(repository.latest_config(store,host['id'])['encrypted_spec'])
    assert spec['hostId']==host['id'] and spec['agent']['bind']==host['mesh_ip'] and not spec['network']['hub']
    assert spec['agent']['token'] not in final['result'] and spec['network']['privateKey'] not in final['result']
    artifact=api.get('/api/v1/vps/'+host['id']+'/enrollment')
    assert artifact.status_code==200 and artifact.headers['Cache-Control']=='no-store'
    assert artifact.headers['X-Artifact-SHA256']==hashlib.sha256(artifact.content).hexdigest()
    repeat=api.post('/api/v1/vps',json=body,headers={'Idempotency-Key':'manual-registration'})
    assert repeat.status_code==202
    with store.engine.connect() as c:assert len(c.execute(select(repository.jobs)).all())==1
    # Preparation may update encrypted desired metadata, but not the hub agent.
    assert state.ensure_agent(store,'vps_one')['applied_generation']==initial_configuration['generation']


def test_default_registration_still_queues_automatic_onboard(api,store):
    host,job,body=register(api,store,mode='automatic')
    assert job['kind']=='vps.onboard'
    changed={**body,'enrollmentMode':'ssh-script'}
    assert api.post('/api/v1/vps',json=changed,headers={'Idempotency-Key':'manual-registration'}).status_code==409


def test_prepare_endpoint_is_privileged_and_does_not_replace_ready_or_revoked_hosts(api,store,initial_configuration):
    assert api.post('/api/v1/vps/vps_one/enrollment/prepare',headers={'Idempotency-Key':'ready'}).status_code==409
    with pytest.raises(DomainError,match='Permission denied'):
        request_preparation(store,Principal('reader',False),'vps_one','denied')
    assert api.post('/api/v1/vps/vps_one/enrollment/prepare',headers={'Authorization':'','Idempotency-Key':'unauthorized'}).status_code==401


def test_prepare_retries_keep_same_keys_generation_and_apply_no_remote_mutation(api,store,initial_configuration,monkeypatch):
    hub(store,initial_configuration);no_remote(monkeypatch)
    host,job,_=register(api,store)
    assert worker.once(store,'prepare',lane='control')
    saved=store.decrypt(repository.latest_config(store,host['id'])['encrypted_spec'])
    response=api.post('/api/v1/vps/'+host['id']+'/enrollment/prepare',headers={'Idempotency-Key':'prepare-again'})
    assert response.status_code==202,response.text
    assert worker.once(store,'retry',lane='control')
    fresh=store.decrypt(repository.latest_config(store,host['id'])['encrypted_spec'])
    assert fresh==saved and store.host(host['id'])['status']=='preparing'



def prepared_node(api, store, initial_configuration, monkeypatch):
    hub(store, initial_configuration)
    host, job, _ = register(api, store)
    assert worker.once(store, "prepare", lane="control")
    assert store.get_job(job["id"])["status"] == "succeeded"
    spec = store.decrypt(repository.latest_config(store, host["id"])["encrypted_spec"])
    requests, hub_updates = [], []
    def apply(config, host_id, desired, store=None):
        assert host_id == "vps_one"
        saved = state.persist_spec(store, host_id, desired)
        config.setdefault("host_specs", {})[host_id] = saved
        state.mark_applied(store, host_id, saved["generation"])
        hub_updates.append(saved)
    monkeypatch.setattr(bootstrap, "_http_apply", apply)
    monkeypatch.setattr(bootstrap, "_connect", lambda *a, **k: pytest.fail("Confirmation must not use SSH"))
    identity = {"identity": "agent_manual", "version": state.AGENT_VERSION, "status": "ready",
                "credentialGeneration": 1, "configGeneration": spec["generation"]}
    observed = {"hostId": host["id"], "phase": "applied", "drift": "in_sync",
                "desiredGeneration": spec["generation"], "appliedGeneration": spec["generation"],
                "digest": hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()}
    class Connection:
        def __init__(self, url, token):
            assert url == "http://" + host["mesh_ip"] + ":1111"
            assert token == spec["agent"]["token"]
        def request(self, method, path, data=None):
            requests.append((method, path))
            assert method == "GET"
            return identity.copy() if path == "/v1/identity" else observed.copy()
        def close(self): pass
    monkeypatch.setattr(worker, "AgentClient", Connection)
    return host, spec, identity, observed, requests, hub_updates


def confirm(api, host, key="confirm"):
    result = api.post("/api/v1/vps/" + host["id"] + "/enrollment/confirm", headers={"Idempotency-Key": key})
    assert result.status_code == 202, result.text
    return result


def test_manual_confirm_requires_live_exact_receipt_then_marks_ready(api, store, initial_configuration, monkeypatch):
    host, spec, identity, observed, requests, updates = prepared_node(api, store, initial_configuration, monkeypatch)
    confirm(api, host)
    assert worker.once(store, "confirm", lane="control")
    assert store.host(host["id"])["status"] == "ready"
    agent = state.ensure_agent(store, host["id"])
    assert agent["remote_identity"] == "agent_manual" and agent["applied_generation"] == spec["generation"]
    assert requests == [("GET", "/v1/identity"), ("GET", "/v1/configuration")]
    assert updates[-1]["network"]["peers"][-1]["allowedIps"] == [host["mesh_ip"] + "/32"]
    assert api.post("/api/v1/vps/" + host["id"] + "/enrollment/confirm", headers={"Idempotency-Key": "new-confirm"}).status_code == 409


@pytest.mark.parametrize("mismatch", ["digest", "hostId", "phase", "appliedGeneration", "version", "credentialGeneration", "identity"])
def test_manual_confirm_refuses_mismatching_live_proof(api, store, initial_configuration, monkeypatch, mismatch):
    host, spec, identity, observed, requests, updates = prepared_node(api, store, initial_configuration, monkeypatch)
    if mismatch == "identity": repository.update_agent(store, host["id"], remote_identity="agent_pinned")
    if mismatch in identity: identity[mismatch] = "wrong"
    else: observed[mismatch] = "wrong"
    confirm(api, host)
    assert worker.once(store, "confirm", lane="control")
    assert store.host(host["id"])["status"] == "preparing"
    assert state.ensure_agent(store, host["id"])["applied_generation"] == 0
    with store.engine.connect() as c:
        job = dict(c.execute(select(repository.jobs).where(repository.jobs.c.kind == "vps.enrollment.confirm")).mappings().one())
    assert job["status"] != "succeeded"


def test_manual_confirm_does_not_use_superseded_spec_or_revoked_agent(api, store, initial_configuration, monkeypatch):
    host, spec, identity, observed, requests, updates = prepared_node(api, store, initial_configuration, monkeypatch)
    confirm(api, host)
    spec["agent"]["terminalEnabled"] = not spec["agent"]["terminalEnabled"]
    state.persist_spec(store, host["id"], spec)
    assert worker.once(store, "confirm", lane="control")
    assert not updates and not requests and store.host(host["id"])["status"] == "preparing"
    confirm(api, host, key="after-change")
    repository.update_agent(store, host["id"], desired_status="revoked")
    assert worker.once(store, "revoked", lane="control")
    assert not updates and not requests



def test_manual_confirmation_cannot_acknowledge_revoke_during_live_probe(api, store, initial_configuration, monkeypatch):
    host, spec, identity, observed, requests, updates = prepared_node(api, store, initial_configuration, monkeypatch)
    original = worker.AgentClient
    class RevokeDuringProbe(original):
        def request(self, method, path, data=None):
            reply = super().request(method, path, data)
            if path == "/v1/configuration":
                repository.update_agent(store, host["id"], desired_status="revoked")
            return reply
    monkeypatch.setattr(worker, "AgentClient", RevokeDuringProbe)
    confirm(api, host)
    assert worker.once(store, "confirm", lane="control")
    agent = state.ensure_agent(store, host["id"])
    assert agent["applied_generation"] == 0 and agent["desired_status"] == "revoked"
    assert agent["remote_identity"] is None and store.host(host["id"])["status"] == "preparing"


from platform_backend.api.tests.test_identity import setup as identity_setup


def test_script_registration_retains_owner_and_stops_after_session_logout(identity_setup, store, monkeypatch):
    app, admin, identity, settings = identity_setup
    host, job, body = register(admin, store)
    assert job["actor_user_id"] == "admin" and job["actor_session_id"]
    assert admin.delete("/api/v1/session").status_code == 204
    monkeypatch.setattr(bootstrap, "prepare_host", lambda *a, **k: pytest.fail("Revoked owner must not prepare configuration"))
    assert worker.once(store, "expired-owner", lane="control")
    assert store.get_job(job["id"])["status"] != "succeeded"
    assert repository.latest_config(store, host["id"]) is None
