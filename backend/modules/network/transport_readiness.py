"""Current transport evidence for discovery, on its existing transaction.

Reported observations are additional requirements; they never create transport
permission. No network I/O or key decryption occurs in this projection.
"""
import json
from sqlalchemy import select,func
from .transport_credentials import deliveries
from .transport_delivery import TransportDelivery,batches


def ready_links(service,records,*,pairs=None):
    revision,raw=records.config()
    if not raw:return {}
    generation=raw['ownerGeneration']
    allocations={a['id']:a for a in records.allocations() if a['active']
        and (pairs is None or (a['gatewayVpsId'],a['exitVpsId']) in pairs)}
    if not allocations:return {}
    broker=TransportDelivery(service.store,service.secrets,clock=service.clock,controller_service=service)
    # Pick the latest intent BEFORE joining a batch: a newer SSH-exported intent
    # or negative without a health batch must not fall back to historical proof.
    floors=select(deliveries.c.link_id,func.max(deliveries.c.sequence).label('sequence')).where(
        deliveries.c.generation==generation,deliveries.c.link_id.in_(allocations)).group_by(deliveries.c.link_id).subquery()
    current=select(deliveries).join(floors,(deliveries.c.link_id==floors.c.link_id)&
        (deliveries.c.sequence==floors.c.sequence)).where(deliveries.c.generation==generation)
    latest={row['link_id']:row for row in records.connection.execute(current).mappings()}
    result={}
    for link_id,row in latest.items():
        intent=json.loads(row['intent']);allocation=allocations[link_id]
        if (intent.get('operation','configure')!='configure' or intent['revision']!=revision
                or intent['incarnation']!=allocation['incarnation']):continue
        batch=records.connection.execute(select(batches).where(batches.c.credential_id==row['id'])).mappings().first()
        if not batch:continue
        until=broker.current_health_until(records.connection,batch)
        if until is not None:result[allocation['gatewayVpsId'],allocation['exitVpsId']]=until
    return result
