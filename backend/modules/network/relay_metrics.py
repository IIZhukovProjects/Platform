"""Independent public relay telemetry validation and projection."""
def relay_metric_sample(value,checked):
    import math,re
    counters={'uploadBytes','downloadBytes','connections','denied','transportErrors','activeConnections'}
    if (not isinstance(value,dict) or set(value)!=counters|{'protocol','runId','startedAt','observedAt'}
            or value['protocol']!='relay-metrics-v1' or not isinstance(value['runId'],str)
            or not re.fullmatch('[a-f0-9]{32}',value['runId'])
            or any(type(value[k]) is not int or not 0<=value[k]<=2**63-1 for k in counters)
            or any(type(value[k]) not in (int,float) or not math.isfinite(value[k]) for k in ('startedAt','observedAt'))
            or type(checked) not in (int,float) or not math.isfinite(checked)
            or not 0<value['startedAt']<=value['observedAt'] or not checked-10<=value['observedAt']<=checked+2):
        raise ValueError('Invalid public relay metric sample')
    return value


COUNTERS=('uploadBytes','downloadBytes','connections','denied','transportErrors')


def rates(current,previous):
    if previous is None or current['runId']!=previous['runId'] or current['startedAt']!=previous['startedAt']:return None,None
    elapsed=current['observedAt']-previous['observedAt']
    if not 0<elapsed<=120 or any(current[k]<previous[k] for k in COUNTERS):return None,None
    return {k:(current[k]-previous[k])/elapsed for k in COUNTERS},elapsed


def application_telemetry(service,records):
    import json
    from sqlalchemy import select,func
    from platform_backend.common.errors import DomainError
    from platform_backend.modules.vps import repository
    from .relay_delivery import RelayDelivery,intents,probes
    from .relay_policy import digest
    from .transport_controller import validate_scope
    revision,raw=records.config()
    if not raw:return []
    proxies={g['vpsId'] for g in raw['topology']['gateways'] if 'proxy' in g['roles']}
    desired={digest([node,'proxy',None],sorted_keys=True)[:24]:(node,'proxy',None) for node in proxies}
    desired.update({digest([a['exitVpsId'],'exit',a['id']],sorted_keys=True)[:24]:(a['exitVpsId'],'exit',a['gatewayVpsId'])
        for a in records.allocations() if a['active'] and a['gatewayVpsId'] in proxies})
    c=records.connection;generation=raw['ownerGeneration'];now=service.clock();broker=RelayDelivery(service)
    floors=select(intents.c.component_id,func.max(intents.c.sequence).label('sequence')).where(
        intents.c.generation==generation).group_by(intents.c.component_id).subquery()
    rows=c.execute(select(intents).join(floors,(intents.c.component_id==floors.c.component_id)&
        (intents.c.sequence==floors.c.sequence)).where(intents.c.generation==generation)).mappings()
    result=[]
    for row in rows:
        if row['component_id'] not in desired or row['operation']!='configure':continue
        try:
            validate_scope(service.store,c,json.loads(row['controller']),service=service)
            broker.validate_plan(c,row);until=broker.current_health_until(c,row)
        except DomainError:continue
        if until is None:continue
        samples=[]
        for probe in c.execute(select(probes).where(probes.c.delivery_id==row['id']).order_by(probes.c.sequence.desc()).limit(8)).mappings():
            status=c.scalar(select(repository.jobs.c.status).where(repository.jobs.c.id==probe['job_id']))
            if status in ('failed','cancelled','outcome-unknown'):
                if not samples:break
                continue
            ack=json.loads(probe['ack'])
            if not ack:continue
            receipt=ack['receipt'];frame=receipt.get('relayMetrics')
            if frame is None:break # No fallback across a newer receipt without telemetry.
            try:frame=relay_metric_sample(frame,receipt['checkedAt'])
            except ValueError:break
            samples.append(frame)
            if len(samples)==2:break
        if not samples or not now<min(until,samples[0]['observedAt']+30):continue
        current=samples[0];speed,window=rates(current,samples[1] if len(samples)>1 else None)
        node,role,gateway=desired[row['component_id']]
        result.append(dict(componentId=row['component_id'],nodeId=node,role=role,viaGatewayId=gateway,
            observedAt=current['observedAt'],validUntil=min(until,current['observedAt']+30,now+60),
            startedAt=current['startedAt'],activeConnections=current['activeConnections'],
            counters={k:current[k] for k in COUNTERS},rates=speed,rateWindowSeconds=window))
    return sorted(result,key=lambda r:(r['nodeId'],r['role'],r['componentId']))


def host_usage(raw,now):
    import json,math
    try:
        value=json.loads(raw);observed=value['observedAt']
        if type(observed) not in (int,float) or not math.isfinite(observed) or not now-120<observed<=now+2:return None
        def number(parent,key,ratio=False):
            group=value.get(parent)
            if not isinstance(group,dict):return None
            n=group.get(key)
            if type(n) not in (int,float) or not math.isfinite(n) or n<0 or ratio and n>1:return None
            return n
        cpu=number('cpu','usageRatio',True);used=number('memory','usedBytes');total=number('memory','totalBytes')
        if used is not None and total is not None and used>total:used=None
        if cpu is None and used is None and total is None:return None
        return dict(observedAt=observed,validUntil=min(observed+120,now+60),cpuRatio=cpu,memoryUsedBytes=used,memoryTotalBytes=total)
    except (ValueError,KeyError,TypeError):return None
