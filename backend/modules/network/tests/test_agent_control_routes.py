from copy import deepcopy
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import update,select,func
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.vps import repository
from platform_backend.modules.vps.models import AGENT_VERSION
from platform_backend.modules.vps.control_routes import configure_pool,public_pool,routes,check_data_ports
from platform_backend.infrastructure.vps.control import AgentControlRoutes
from platform_backend.infrastructure.vps import endpoints,client
from .test_egress_discovery import system,ADMIN

TOKEN="foreign-control-token-known-only-to-backend"
IDENTITY={"identity":"agent_"+"1"*32,"credentialGeneration":1,"status":"ready","version":AGENT_VERSION}


def seed(system):
    for index,ident in enumerate(("ru1","ru2","de","nl"),1):
        host=system.store.host(ident);public=json.loads(host["public"])
        public.update(sshHost="192.0.2."+str(index),sshPort=22,sshUser="root",hostKeyFingerprint="SHA256:test-pin-"+ident,
            agentUrl="http://10.77.0."+str(index)+":1111")
        with system.store.engine.begin() as connection:
            connection.execute(update(repository.hosts).where(repository.hosts.c.id==ident).values(mesh_ip="10.77.0."+str(index),
                public=json.dumps(public),credential=system.store.encrypt({"password":"private-gateway-password","agent_token":TOKEN if ident=="de" else "token-"+ident})))
        repository.ensure_agent(system.store,ident)
    return "http://10.77.0.3:1111"


def test_control_pool_is_explicit_cas_and_reserves_ports_after_removal(system):
    seed(system)
    first=configure_pool(system.store,ADMIN,"de",{"gatewayVpsIds":["ru1","ru2"]},0)
    assert first["revision"]==1 and {r["localPort"] for r in first["routes"]}=={15000}
    assert all(r["status"]=="unverified" for r in first["routes"])
    second=configure_pool(system.store,ADMIN,"nl",{"gatewayVpsIds":["ru1"]},0)
    assert second["routes"][0]["localPort"]==15001
    assert configure_pool(system.store,ADMIN,"de",{"gatewayVpsIds":["ru2","ru1"]},1)==first
    with pytest.raises(DomainError,match="revision changed"):configure_pool(system.store,ADMIN,"de",{"gatewayVpsIds":[]},0)
    removed=configure_pool(system.store,ADMIN,"de",{"gatewayVpsIds":[]},1)
    assert removed["revision"]==2 and not any(r["active"] for r in removed["routes"])
    restored=configure_pool(system.store,ADMIN,"de",{"gatewayVpsIds":["ru1"]},2)
    current=next(r for r in restored["routes"] if r["active"])
    assert current["localPort"]==15000 and current["incarnation"]==2
    with system.store.engine.connect() as connection:
        with pytest.raises(ValueError,match="reserved"):check_data_ports(connection,[{"gatewayVpsId":"ru1","localSshPort":15000}])


def test_control_pool_requires_management_permissions_and_existing_links(system):
    seed(system)
    with pytest.raises(DomainError,match="Permission denied"):
        configure_pool(system.store,Principal("network-only",False,(("platform",None,("network.internet.manage",)),)),"de",{"gatewayVpsIds":["ru1"]},0)
    for target,gateways in (("ru1",["ru2"]),("nl",["ru2"]),("de",["source"]),("de",["ru1","ru1"])):
        with pytest.raises(DomainError):configure_pool(system.store,ADMIN,target,{"gatewayVpsIds":gateways},0)


class Tunnel:
    created=[]
    def __init__(self,ssh,target):
        self.ssh=ssh;self.target=target;self.closed=False
        self.server=SimpleNamespace(server_address=("127.0.0.1",49001))
        self.created.append(self)
    def active(self):return not self.closed
    def close(self):self.closed=True


def test_backend_control_uses_gateway_pin_and_native_probe_before_payload(system,monkeypatch):
    url=seed(system);configure_pool(system.store,ADMIN,"de",{"gatewayVpsIds":["ru1"]},0)
    events=[]
    def probe(request):
        events.append("probe")
        assert request.headers["Authorization"]=="Bearer "+TOKEN
        assert str(request.url)=="http://127.0.0.1:49001/v1/identity"
        return httpx.Response(200,json=IDENTITY)
    provider=AgentControlRoutes(system.store,http_factory=lambda:httpx.Client(transport=httpx.MockTransport(probe)))
    monkeypatch.setattr(endpoints,"Tunnel",Tunnel);Tunnel.created=[]
    def connect(credentials,state):
        events.append("ssh")
        assert credentials["ssh_host"]=="192.0.2.1"
        assert credentials["expected_fingerprint"]=="SHA256:test-pin-ru1"
        assert credentials["agent_token"]!=TOKEN
        return object(),"pin"
    resolver=endpoints.AgentEndpointResolver(lambda url:pytest.fail("Foreign SSH must not be used"),enabled=False,connector=connect,control_lookup=provider)
    def respond(request):
        # A direct listener could accept a POST and then lose its response.
        # Use the assigned control route before sending any such request.
        assert request.url.host=="127.0.0.1", "Assigned control must precede the first payload"
        events.append("payload")
        assert request.headers["Authorization"]=="Bearer "+TOKEN
        return httpx.Response(202,json={"status":"queued"})
    connection=client.AgentClient(url,TOKEN);connection.client.close()
    connection.client=httpx.Client(transport=httpx.MockTransport(respond),headers={"Authorization":"Bearer "+TOKEN})
    try:
        with endpoints.resolver_scope(resolver):
            result=connection.request("POST","/v1/commands",{"commandId":"safe"})
            assert result["_transport"]=={"mode":"icmp-control","degraded":True,"gatewayVpsId":"ru1"}
            assert events==["ssh","probe","payload"]
            assert Tunnel.created[0].target==("127.0.0.1",15000)
            connection.request("GET","/v1/identity")
            assert events.count("probe")==1
            configure_pool(system.store,ADMIN,"de",{"gatewayVpsIds":[]},1)
            with pytest.raises(RuntimeError,match="No verified"):
                connection.request("POST","/v1/commands",{"commandId":"withdrawn"})
            assert Tunnel.created[0].closed
            assert events.count("payload")==2
    finally:connection.close();resolver.close()


@pytest.mark.parametrize("fault",["wrong_identity","revoked_during_probe","credential_changed"])
def test_failed_or_superseded_native_probe_sends_no_mutation(system,monkeypatch,fault):
    url=seed(system);configure_pool(system.store,ADMIN,"de",{"gatewayVpsIds":["ru1"]},0)
    if fault=="wrong_identity":
        from platform_backend.modules.vps.state_repository import agents
        with system.store.engine.begin() as connection:
            connection.execute(update(agents).where(agents.c.host_id=="de").values(remote_identity="agent_"+"2"*32))
    def probe(request):
        if fault=="revoked_during_probe":
            from platform_backend.modules.vps.state_repository import agents
            with system.store.engine.begin() as connection:connection.execute(update(agents).where(agents.c.host_id=="de").values(desired_status="revoked"))
        elif fault=="credential_changed":
            with system.store.engine.begin() as connection:connection.execute(update(repository.hosts).where(repository.hosts.c.id=="de").values(credential=system.store.encrypt({"agent_token":"rotated"})))
        return httpx.Response(200,json=IDENTITY)
    provider=AgentControlRoutes(system.store,http_factory=lambda:httpx.Client(transport=httpx.MockTransport(probe)))
    monkeypatch.setattr(endpoints,"Tunnel",Tunnel);Tunnel.created=[]
    resolver=endpoints.AgentEndpointResolver(lambda url:pytest.fail("No foreign SSH fallback"),connector=lambda *args:(object(),"pin"),control_lookup=provider)
    try:
        with pytest.raises(RuntimeError,match="No verified"):resolver.resolve(url)
        assert Tunnel.created[0].closed
        assert all(r["verifiedUntil"]==0 for r in public_pool(system.store,"de")["routes"])
    finally:resolver.close()


def test_control_gateway_failover_stays_on_same_foreign_agent(system,monkeypatch):
    url=seed(system);configure_pool(system.store,ADMIN,"de",{"gatewayVpsIds":["ru1","ru2"]},0)
    provider=AgentControlRoutes(system.store,http_factory=lambda:httpx.Client(transport=httpx.MockTransport(lambda request:httpx.Response(200,json=IDENTITY))))
    monkeypatch.setattr(endpoints,"Tunnel",Tunnel);Tunnel.created=[]
    attempts=[]
    def connect(credentials,state):
        attempts.append(credentials["ssh_host"])
        if len(attempts)==1:raise OSError("first gateway unavailable")
        return object(),"pin"
    resolver=endpoints.AgentEndpointResolver(lambda url:pytest.fail("No foreign SSH"),connector=connect,control_lookup=provider)
    try:
        assert resolver.resolve(url)=="http://127.0.0.1:49001"
        assert len(set(attempts))==2
        assert sum(r["status"]=="verified" for r in public_pool(system.store,"de")["routes"])==1
    finally:resolver.close()



def test_authority_revoked_while_creating_route_is_rechecked_before_post(system,monkeypatch):
    url=seed(system);configure_pool(system.store,ADMIN,"de",{"gatewayVpsIds":["ru1"]},0)
    valid=True;payloads=[]
    def probe(request):
        nonlocal valid
        valid=False
        return httpx.Response(200,json=IDENTITY)
    provider=AgentControlRoutes(system.store,http_factory=lambda:httpx.Client(transport=httpx.MockTransport(probe)))
    monkeypatch.setattr(endpoints,"Tunnel",Tunnel)
    resolver=endpoints.AgentEndpointResolver(lambda url:pytest.fail("No legacy fallback"),connector=lambda *args:(object(),"pin"),control_lookup=provider)
    def respond(request):
        if request.url.host!="127.0.0.1":raise httpx.ConnectError("direct unavailable",request=request)
        payloads.append(request)
        return httpx.Response(202,json={"status":"queued"})
    connection=client.AgentClient(url,TOKEN);connection.client.close()
    connection.client=httpx.Client(transport=httpx.MockTransport(respond))
    def authority():
        if not valid:raise PermissionError("Controller scope revoked")
    try:
        with endpoints.resolver_scope(resolver),client.agent_authority_scope(authority):
            with pytest.raises(PermissionError,match="revoked"):
                connection.request("POST","/v1/commands",{"commandId":"must-not-send"})
        assert not payloads
    finally:connection.close();resolver.close()


def test_control_pool_http_is_admin_only_and_uses_revision_preconditions(system):
    from fastapi.testclient import TestClient
    from platform_backend.app import create_app
    seed(system)
    app=create_app(system.store,"control-pool-test-token")
    with TestClient(app,client=("127.0.0.1",50000),headers={"Authorization":"Bearer control-pool-test-token"}) as http:
        path="/api/v1/vps/de/agent/control-routes"
        assert http.get(path).json()["revision"]==0
        created=http.put(path,json={"gatewayVpsIds":["ru1"]},headers={"If-Match":'"0"'})
        assert created.status_code==200,created.text
        assert created.headers["Cache-Control"]=="no-store"
        assert created.json()["routes"][0]["status"]=="unverified"
        assert http.put(path,json={"gatewayVpsIds":[]},headers={"If-Match":'"0"'}).status_code==412
        assert http.get(path,headers={"Authorization":""}).status_code==401
        assert http.get(path,headers={"Authorization":system.authorization}).status_code==401



def test_control_mutation_with_unknown_outcome_is_not_replayed(system,monkeypatch):
    url=seed(system);configure_pool(system.store,ADMIN,"de",{"gatewayVpsIds":["ru1"]},0)
    provider=AgentControlRoutes(system.store,http_factory=lambda:httpx.Client(transport=httpx.MockTransport(lambda request:httpx.Response(200,json=IDENTITY))))
    monkeypatch.setattr(endpoints,"Tunnel",Tunnel)
    resolver=endpoints.AgentEndpointResolver(lambda url:pytest.fail("No legacy fallback"),connector=lambda *args:(object(),"pin"),control_lookup=provider)
    attempts=[]
    def respond(request):
        if request.url.host!="127.0.0.1":raise httpx.ConnectError("direct unavailable",request=request)
        attempts.append(request)
        raise httpx.ReadTimeout("receipt lost",request=request)
    connection=client.AgentClient(url,TOKEN);connection.client.close()
    connection.client=httpx.Client(transport=httpx.MockTransport(respond))
    try:
        with endpoints.resolver_scope(resolver):
            with pytest.raises(httpx.ReadTimeout):connection.request("POST","/v1/commands",{"commandId":"one"})
        assert len(attempts)==1
    finally:connection.close();resolver.close()


def test_unpinned_gateway_is_never_contacted_for_control(system):
    url=seed(system);configure_pool(system.store,ADMIN,"de",{"gatewayVpsIds":["ru1"]},0)
    gateway=system.store.host("ru1");public=json.loads(gateway["public"]);public.pop("hostKeyFingerprint")
    with system.store.engine.begin() as connection:connection.execute(update(repository.hosts).where(repository.hosts.c.id=="ru1").values(public=json.dumps(public)))
    provider=AgentControlRoutes(system.store)
    resolver=endpoints.AgentEndpointResolver(lambda url:pytest.fail("No foreign SSH"),connector=lambda *args:pytest.fail("Unpinned gateway must not receive credentials"),control_lookup=provider)
    try:
        assert resolver.allows(url)
        with pytest.raises(RuntimeError,match="No verified"):resolver.resolve(url)
    finally:resolver.close()



def test_schema31_upgrade_adds_control_registry_without_losing_workload_identity(system):
    from sqlalchemy import delete
    from platform_backend.modules.vps.schema import initialize,versions
    from platform_backend.modules.vps.control_routes import pools
    from platform_backend.modules.observability.repository import workload_identities
    with system.store.engine.connect() as connection:
        old=[dict(row) for row in connection.execute(select(workload_identities)).mappings()]
    with system.store.engine.begin() as connection:
        routes.drop(connection);pools.drop(connection)
        connection.execute(delete(versions).where(versions.c.version==32))
    initialize(system.store.engine)
    with system.store.engine.connect() as connection:
        assert [dict(row) for row in connection.execute(select(workload_identities)).mappings()]==old
        assert connection.scalar(select(versions.c.version).where(versions.c.version==32))==32
        assert connection.execute(select(routes)).all()==[]


from .test_receipt_transactions import postgres_system


def test_control_discovery_is_read_only_without_agent_initialization(postgres_system,monkeypatch):
    from sqlalchemy import event
    system=postgres_system;url=seed(system)
    configure_pool(system.store,ADMIN,'de',{'gatewayVpsIds':['ru1']},0)
    monkeypatch.setattr(repository,'ensure_agent',lambda *a,**k:pytest.fail('Read discovery attempted agent initialization'))
    statements=[]
    def capture(c,cursor,statement,parameters,context,many):statements.append(statement)
    event.listen(system.store.engine,'before_cursor_execute',capture)
    try:
        plans=AgentControlRoutes(system.store).routes(url)
        assert len(plans)==1
        assert statements and all(s.lstrip().upper().startswith('SELECT') for s in statements)
        assert not any('FOR UPDATE' in s.upper() for s in statements)
    finally:event.remove(system.store.engine,'before_cursor_execute',capture)


def test_control_discovery_does_not_wait_for_shared_native_authority(postgres_system):
    from concurrent.futures import ThreadPoolExecutor
    from platform_backend.modules.vps.state_repository import agents
    system=postgres_system;url=seed(system)
    configure_pool(system.store,ADMIN,'de',{'gatewayVpsIds':['ru1']},0)
    provider=AgentControlRoutes(system.store)
    with system.store.engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
        list(reader.execute(select(agents).where(agents.c.host_id.in_(('de','ru1')))
            .order_by(agents.c.host_id).with_for_update(read=True)))
        pending=pool.submit(provider.routes,url)
        try:assert len(pending.result(2))==1
        finally:reader.rollback()
        assert len(pending.result(5))==1


def test_missing_native_enrollment_is_rejected_without_creating_state(postgres_system):
    from platform_backend.modules.vps.state_repository import agents
    system=postgres_system;seed(system);provider=AgentControlRoutes(system.store)
    with system.store.engine.connect() as c:before=c.scalar(select(func.count()).select_from(agents))
    with pytest.raises(ValueError,match='enrollment is missing'):provider._agent('never-enrolled')
    with system.store.engine.connect() as c:assert c.scalar(select(func.count()).select_from(agents))==before



def test_control_identity_receipt_commits_alongside_network_authority_reader(postgres_system):
    from concurrent.futures import ThreadPoolExecutor
    from platform_backend.modules.vps.control_routes import record_verified
    system=postgres_system;seed(system)
    configure_pool(system.store,ADMIN,'de',{'gatewayVpsIds':['ru1']},0)
    with system.store.engine.connect() as c:row=dict(c.execute(select(routes)).mappings().one())
    target=system.store.host('de');gateway=system.store.host('ru1');pin=json.loads(gateway['public'])['hostKeyFingerprint']
    with system.store.engine.connect() as reader,ThreadPoolExecutor(max_workers=1) as pool:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721430)')
        future=pool.submit(record_verified,system.store,row,IDENTITY,target['credential'],gateway['credential'],pin)
        try:future.result(2)
        finally:reader.rollback()
    assert public_pool(system.store,'de')['routes'][0]['status']=='verified'


def test_control_identity_receipts_serialize_one_route_without_blocking_another(postgres_system,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor,TimeoutError
    from threading import Event,current_thread
    from sqlalchemy import event
    from platform_backend.modules.vps.control_routes import record_verified
    system=postgres_system;seed(system)
    configure_pool(system.store,ADMIN,'de',{'gatewayVpsIds':['ru1','ru2']},0)
    with system.store.engine.connect() as c:rows={r['gateway']:dict(r) for r in c.execute(select(routes)).mappings()}
    target=system.store.host('de');gateways={g:system.store.host(g) for g in rows};entered=Event();release=Event()
    def held(c,cursor,statement,parameters,context,many):
        if current_thread().name.startswith('held-proof') and statement.startswith('UPDATE vps_agent_control_routes'):
            entered.set();assert release.wait(5)
    event.listen(system.store.engine,'before_cursor_execute',held)
    def prove(gateway):
        host=gateways[gateway]
        return record_verified(system.store,rows[gateway],IDENTITY,target['credential'],host['credential'],json.loads(host['public'])['hostKeyFingerprint'])
    try:
        with ThreadPoolExecutor(max_workers=1,thread_name_prefix='held-proof') as first,ThreadPoolExecutor(max_workers=2) as others:
            one=first.submit(prove,'ru1')
            try:
                assert entered.wait(3)
                same=others.submit(prove,'ru1');different=others.submit(prove,'ru2')
                different.result(2)
                with pytest.raises(TimeoutError):same.result(.2)
            finally:release.set()
            one.result(5);same.result(5)
    finally:release.set();event.remove(system.store.engine,'before_cursor_execute',held)
    assert all(r['status']=='verified' for r in public_pool(system.store,'de')['routes'])


def test_control_identity_receipt_fences_pool_revocation_until_commit(postgres_system,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor,TimeoutError
    from threading import Event,current_thread
    from sqlalchemy import event
    from platform_backend.modules.vps.control_routes import record_verified
    system=postgres_system;seed(system)
    configure_pool(system.store,ADMIN,'de',{'gatewayVpsIds':['ru1']},0)
    with system.store.engine.connect() as c:row=dict(c.execute(select(routes)).mappings().one())
    target=system.store.host('de');gateway=system.store.host('ru1');pin=json.loads(gateway['public'])['hostKeyFingerprint'];entered=Event();release=Event()
    def held(c,cursor,statement,parameters,context,many):
        if current_thread().name.startswith('held-proof') and statement.startswith('UPDATE vps_agent_control_routes'):
            entered.set();assert release.wait(5)
    event.listen(system.store.engine,'before_cursor_execute',held)
    try:
        with ThreadPoolExecutor(max_workers=1,thread_name_prefix='held-proof') as proof,ThreadPoolExecutor(max_workers=1) as changes:
            done=proof.submit(record_verified,system.store,row,IDENTITY,target['credential'],gateway['credential'],pin)
            try:
                assert entered.wait(3)
                revoked=changes.submit(configure_pool,system.store,ADMIN,'de',{'gatewayVpsIds':[]},1)
                with pytest.raises(TimeoutError):revoked.result(.2)
            finally:release.set()
            done.result(5);revoked.result(5)
    finally:release.set();event.remove(system.store.engine,'before_cursor_execute',held)
    with pytest.raises(DomainError):record_verified(system.store,row,IDENTITY,target['credential'],gateway['credential'],pin)
    assert not any(r['active'] for r in public_pool(system.store,'de')['routes'])


@pytest.mark.parametrize('change',['target-credential','gateway-credential','agent-revoke'])
def test_control_identity_receipt_holds_identity_until_credential_or_agent_change(postgres_system,change):
    from concurrent.futures import ThreadPoolExecutor,TimeoutError
    from threading import Event,current_thread
    from sqlalchemy import event
    from platform_backend.modules.vps.control_routes import record_verified
    system=postgres_system;seed(system)
    configure_pool(system.store,ADMIN,'de',{'gatewayVpsIds':['ru1']},0)
    with system.store.engine.connect() as c:row=dict(c.execute(select(routes)).mappings().one())
    target=system.store.host('de');gateway=system.store.host('ru1');pin=json.loads(gateway['public'])['hostKeyFingerprint'];entered=Event();release=Event()
    def held(c,cursor,statement,parameters,context,many):
        if current_thread().name.startswith('held-proof') and statement.startswith('UPDATE vps_agent_control_routes'):
            entered.set();assert release.wait(5)
    def mutate():
        if change=='agent-revoke':repository.update_agent(system.store,'de',desired_status='revoked')
        else:system.store.save_host('de' if change=='target-credential' else 'ru1',credential=system.store.encrypt({'agent_token':'rotated-token'}))
    event.listen(system.store.engine,'before_cursor_execute',held)
    try:
        with ThreadPoolExecutor(max_workers=1,thread_name_prefix='held-proof') as proof,ThreadPoolExecutor(max_workers=1) as changes:
            done=proof.submit(record_verified,system.store,row,IDENTITY,target['credential'],gateway['credential'],pin)
            try:
                assert entered.wait(3)
                mutation=changes.submit(mutate)
                with pytest.raises(TimeoutError):mutation.result(.2)
            finally:release.set()
            done.result(5);mutation.result(5)
    finally:release.set();event.remove(system.store.engine,'before_cursor_execute',held)
    with system.store.engine.connect() as c:until=c.scalar(select(routes.c.verified_until).where(routes.c.id==row['id']))
    with pytest.raises(DomainError):record_verified(system.store,row,IDENTITY,target['credential'],gateway['credential'],pin)
    with system.store.engine.connect() as c:assert c.scalar(select(routes.c.verified_until).where(routes.c.id==row['id']))==until
