"""Bounded public TUN/probe telemetry, never endpoints, credentials or payloads."""
import math,re
COUNTERS={'receivedBytes','sentBytes','receiveErrors','transmitErrors','receiveDrops','transmitDrops'}

def validate_metrics(value,checked):
    if (not isinstance(value,dict) or set(value)!=COUNTERS|{'protocol','counterEpoch','observedAt','probes'}
            or value['protocol']!='transport-metrics-v1' or not isinstance(value['counterEpoch'],str)
            or not re.fullmatch('[a-f0-9]{32}',value['counterEpoch'])
            or any(type(value[k]) is not int or not 0<=value[k]<=2**64-1 for k in COUNTERS)
            or type(value['observedAt']) not in (int,float) or not math.isfinite(value['observedAt'])
            or type(checked) not in (int,float) or not math.isfinite(checked)
            or not 0<value['observedAt'] or not checked-10<=value['observedAt']<=checked+2
            or not isinstance(value['probes'],dict) or set(value['probes'])!={'ipv4','ipv6'}):
        raise ValueError('Invalid transport metric frame')
    for probe in value['probes'].values():
        if (not isinstance(probe,dict) or set(probe)!={'sent','received','rttMinMs','rttAvgMs','rttMaxMs'}
                or type(probe['sent']) is not int or probe['sent']!=3
                or type(probe['received']) is not int or not 1<=probe['received']<=probe['sent']
                or any(type(probe[k]) not in (int,float) or not math.isfinite(probe[k])
                    or not 0<=probe[k]<=60000 for k in ('rttMinMs','rttAvgMs','rttMaxMs'))
                or not probe['rttMinMs']<=probe['rttAvgMs']<=probe['rttMaxMs']):
            raise ValueError('Invalid inner transport probe metrics')
    return value


def application_telemetry(service,records):
    import json
    from sqlalchemy import select
    from platform_backend.common.errors import DomainError
    from .transport_credentials import deliveries
    from .transport_delivery import TransportDelivery,batches,probes
    from .transport_controller import validate_scope
    revision,raw=records.config()
    if not raw:return []
    c=records.connection;now=service.clock();result=[]
    broker=TransportDelivery(service.store,service.secrets,clock=service.clock,controller_service=service)
    for allocation in records.allocations():
        if not allocation['active']:continue
        latest=c.execute(select(deliveries).where(deliveries.c.link_id==allocation['id'],
            deliveries.c.generation==raw['ownerGeneration']).order_by(deliveries.c.sequence.desc()).limit(1)).mappings().first()
        if not latest:continue
        row=c.execute(select(batches).where(batches.c.credential_id==latest['id'])).mappings().first()
        if not row or row['operation']!='configure':continue
        try:
            scope=broker.batch_controller(c,row)
            if scope is None:continue
            validate_scope(service.store,c,scope,service=service)
            intent=broker.intent(c,row)
            if intent['revision']!=revision or intent['incarnation']!=allocation['incarnation']:continue
            until=broker.current_health_until(c,row)
            if until is None:continue
            for probe in c.execute(select(probes).where(probes.c.batch_id==row['id']).order_by(probes.c.sequence.desc()).limit(8)).mappings():
                ack=json.loads(probe['acks'])
                if len(ack)!=2:continue
                if broker.healthy_until(c,row,probe) is None:break
                for saved in ack.values():
                    receipt=saved['receipt'];frame=receipt.get('transportMetrics')
                    if frame is None:continue
                    frame=validate_metrics(frame,receipt['checkedAt'])
                    expiry=min(until,frame['observedAt']+30,now+60)
                    if now>=expiry:continue
                    node=receipt['nodeId']
                    result.append(dict(linkId=allocation['id'],nodeId=node,
                        gatewayId=allocation['gatewayVpsId'],exitId=allocation['exitVpsId'],
                        side='entry' if node==allocation['gatewayVpsId'] else 'exit',
                        observedAt=frame['observedAt'],validUntil=expiry,probes=frame['probes'],
                        counters={k:frame[k] for k in COUNTERS}))
                break # Never use an older frame behind a completed probe lacking telemetry.
        except (DomainError,ValueError):continue
    return sorted(result,key=lambda s:(s['gatewayId'],s['exitId'],s['nodeId']))
