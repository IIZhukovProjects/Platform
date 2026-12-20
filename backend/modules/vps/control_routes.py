"""Privileged management-hop intent; ports stay reserved after pool removal."""
from contextlib import contextmanager
import json
import time
from uuid import uuid4

from pydantic import BaseModel,ConfigDict,Field
from sqlalchemy import Table,Column,String,Integer,Float,Text,UniqueConstraint,select,insert,update

from platform_backend.infrastructure.database import metadata,authority_transaction,authority_advisory_lock
from platform_backend.common.errors import DomainError
from platform_backend.modules.network.egress_contracts import InternetConfiguration,FIXED_TRANSPORT_PORTS
from platform_backend.modules.network.egress_topology import compile_topology
from platform_backend.modules.network.egress_repository import Records
from . import repository

pools=Table("vps_agent_control_pools",metadata,
    Column("target",String,primary_key=True),Column("revision",Integer,nullable=False))
routes=Table("vps_agent_control_routes",metadata,
    Column("id",String,primary_key=True),Column("target",String,nullable=False),
    Column("gateway",String,nullable=False),Column("port",Integer,nullable=False),
    Column("revision",Integer,nullable=False),Column("incarnation",Integer,nullable=False),
    Column("active",Integer,nullable=False),Column("verified_until",Float,nullable=False),
    Column("verified_identity",String),Column("verified_generation",Integer),
    UniqueConstraint("gateway","target"),UniqueConstraint("gateway","port"))


class ControlPool(BaseModel):
    model_config=ConfigDict(extra="forbid")
    gatewayVpsIds:list[str]=Field(max_length=256)


@contextmanager
def transaction(store, *, read_authority=False):
    with authority_transaction(store.engine,read_authority=read_authority) as connection:
        if store.engine.dialect.name=="sqlite":connection.exec_driver_sql("BEGIN IMMEDIATE")
        authority_advisory_lock(connection, 721430)
        authority_advisory_lock(connection, 721411)
        yield connection


def assignments(store,connection):
    _,raw=Records(connection).config()
    if not raw:raise DomainError("conflict","Internet gateway assignments are not configured")
    config=InternetConfiguration.model_validate(raw)
    hosts={h["id"]:h for h in store.list_hosts(connection=connection) if h["status"]!="detached"}
    labels={key:json.loads(row["public"]).get("labels",{}) for key,row in hosts.items()}
    try:compiled=compile_topology(config.topology,labels)
    except ValueError:raise DomainError("conflict","Internet gateway assignments require reconciliation") from None
    return {(a.source_vps_id,a.exit_vps_id) for a in compiled.links},hosts,labels


def public_pool(store,target):
    with store.engine.connect() as connection:
        revision=connection.scalar(select(pools.c.revision).where(pools.c.target==target)) or 0
        values=connection.execute(select(routes).where(routes.c.target==target).order_by(routes.c.gateway)).mappings().all()
    return {"vpsId":target,"revision":revision,"routes":[dict(id=r["id"],gatewayVpsId=r["gateway"],
        localPort=r["port"],incarnation=r["incarnation"],active=bool(r["active"]),
        verifiedUntil=r["verified_until"],status="verified" if r["active"] and r["verified_until"]>time.time() else "unverified") for r in values]}


def configure_pool(store,actor,target,body,expected):
    actor.require("vps.agent.manage");actor.require("vps.prepare")
    desired=ControlPool.model_validate(body)
    if len(set(desired.gatewayVpsIds))!=len(desired.gatewayVpsIds):raise DomainError("invalid_input","Duplicate control gateway")
    with transaction(store) as connection:
        allowed,hosts,labels=assignments(store,connection)
        if target not in hosts or labels[target].get("vpn.exit")!="true" or labels[target].get("region") in (None,"RU"):
            raise DomainError("invalid_input","Control target must be an assigned foreign VPN exit")
        if any((gateway,target) not in allowed or labels.get(gateway,{}).get("region")!="RU" for gateway in desired.gatewayVpsIds):
            raise DomainError("forbidden","Control hop must be an explicitly assigned Russian gateway")
        current=connection.scalar(select(pools.c.revision).where(pools.c.target==target)) or 0
        if current!=expected:raise DomainError("revision_mismatch","Control pool revision changed")
        existing=[dict(r) for r in connection.execute(select(routes)).mappings()]
        active={r["gateway"] for r in existing if r["target"]==target and r["active"]}
        if active==set(desired.gatewayVpsIds) and current:return public_pool(store,target)
        revision=current+1
        if current:
            connection.execute(update(pools).where(pools.c.target==target).values(revision=revision))
        else:connection.execute(insert(pools).values(target=target,revision=revision))
        connection.execute(update(routes).where(routes.c.target==target).values(active=0,verified_until=0))
        data=Records(connection).allocations()
        for gateway in sorted(desired.gatewayVpsIds):
            old=next((r for r in existing if r["target"]==target and r["gateway"]==gateway),None)
            if old:
                connection.execute(update(routes).where(routes.c.id==old["id"]).values(active=1,revision=revision,
                    incarnation=old["incarnation"]+1,verified_until=0,verified_identity=None,verified_generation=None))
                continue
            reserved={r["port"] for r in existing if r["gateway"]==gateway}
            reserved|={r["localSshPort"] for r in data if r["gatewayVpsId"]==gateway}
            port=next((p for p in range(15000,20000) if p not in reserved),None)
            if port is None:raise DomainError("conflict","Control loopback port space is exhausted")
            row=dict(id="actrl_"+uuid4().hex,target=target,gateway=gateway,port=port,
                revision=revision,incarnation=1,active=1,verified_until=0,verified_identity=None,verified_generation=None)
            connection.execute(insert(routes).values(**row));existing.append(row)
        from .control_delivery import withdraw_in_transaction
        for removed in existing:
            if removed['target']==target and removed['active'] and removed['gateway'] not in desired.gatewayVpsIds:
                withdraw_in_transaction(store,connection,actor,removed)
        from .state_repository import audit_events
        connection.execute(insert(audit_events).values(id=repository.identifier("audit"),host_id=target,
            action="agent.control.configure",actor=actor.user_id,operation_id=None,created_at=time.time(),
            details=json.dumps({"revision":revision,"gatewayVpsIds":sorted(desired.gatewayVpsIds)})))
    return public_pool(store,target)


def check_data_ports(connection,allocations):
    if any(a.get("active",True) and a["localSshPort"] in FIXED_TRANSPORT_PORTS for a in allocations):
        raise ValueError("Data tunnel port conflicts with reserved fixed service endpoint; migrate allocation explicitly")
    reserved={(r["gateway"],r["port"]) for r in connection.execute(select(routes)).mappings()}
    if any((a["gatewayVpsId"],a["localSshPort"]) in reserved for a in allocations):
        raise ValueError("Data tunnel port conflicts with reserved agent control port")


def configured(store,target):
    with store.engine.connect() as connection:return connection.scalar(select(pools.c.revision).where(pools.c.target==target)) is not None


def candidates(store,target):
    with store.engine.connect() as connection:
        allowed,hosts,labels=assignments(store,connection)
        values=[dict(r) for r in connection.execute(select(routes).join(pools,pools.c.target==routes.c.target).where(routes.c.target==target,routes.c.active==1,routes.c.revision==pools.c.revision)).mappings()]
    return [r for r in values if (r["gateway"],target) in allowed and r["gateway"] in hosts
        and labels[r["gateway"]].get("region")=="RU" and hosts[r["gateway"]]["status"]=="ready"]


def record_verified(store,row,identity,credential_stamp,gateway_credential,gateway_pin,*,clock=time.time):
    # Identity proof is performed only by the private backend transport probe.
    from platform_backend.modules.network.receipt_transaction import receipt_transaction
    # This commits only one identity-proof receipt. Pool/configuration changes
    # retain exclusive network authority; independent receipts/readers may share
    # it while the exact route row serializes this proof's update.
    with receipt_transaction(store,routes,row['id']) as connection:
        current=connection.execute(select(routes).where(routes.c.id==row["id"])).mappings().first()
        pool=connection.scalar(select(pools.c.revision).where(pools.c.target==row["target"]))
        locked_hosts={h['id']:h for h in connection.execute(select(repository.hosts).where(
            repository.hosts.c.id.in_((row['target'],row['gateway']))).order_by(
                repository.hosts.c.id).with_for_update(read=True)).mappings()}
        host=locked_hosts.get(row['target'])
        if (not current or not current["active"] or current["revision"]!=row["revision"] or pool!=row["revision"]
                or current["incarnation"]!=row["incarnation"] or not host or host["credential"]!=credential_stamp):
            raise DomainError("conflict","Agent control authority changed during probe")
        allowed,hosts,labels=assignments(store,connection)
        gateway=hosts.get(row["gateway"])
        if ((row["gateway"],row["target"]) not in allowed or not gateway or gateway["status"]!="ready"
                or labels[row["gateway"]].get("region")!="RU" or gateway["credential"]!=gateway_credential
                or json.loads(gateway["public"]).get("hostKeyFingerprint")!=gateway_pin):
            raise DomainError("forbidden","Control assignment or gateway credential was withdrawn")
        from .state_repository import agents
        states={a["host_id"]:a for a in connection.execute(select(agents).where(
            agents.c.host_id.in_((row["target"],row["gateway"]))).order_by(
                agents.c.host_id).with_for_update(read=True)).mappings()}
        if len(states)!=2 or any(a["status"]=="revoked" or a["desired_status"]=="revoked" for a in states.values()):
            raise DomainError("forbidden","Agent was revoked during control probe")
        target_state=states[row["target"]]
        if (identity["credentialGeneration"]<target_state["credential_generation"]
                or identity["version"]!=target_state["desired_version"]
                or target_state["remote_identity"] and target_state["remote_identity"]!=identity["identity"]):
            raise DomainError("conflict","Native identity changed during control probe")
        from platform_backend.infrastructure.execution import checkpoint
        checkpoint(connection)
        connection.execute(update(routes).where(routes.c.id==row["id"]).values(
            verified_until=clock()+30,verified_identity=identity["identity"],verified_generation=identity["credentialGeneration"]))
