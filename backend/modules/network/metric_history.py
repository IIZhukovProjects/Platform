"""Fixed project-tenant queries for a live assigned VPN application only."""
import hashlib,json,math
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from .egress_contracts import InternetConfiguration
SPECS={
 'http_download_rate':('http','download_bytes_per_second','bytes/s'),
 'http_upload_rate':('http','upload_bytes_per_second','bytes/s'),
 'http_connections':('http','active_connections','connections'),
 'http_errors':('http','errors','count'),
 'transport_rtt':('transport','rtt_ms','ms'),
 'transport_loss':('transport','loss_ratio','ratio'),
 'transport_received':('transport','received_bytes','bytes'),
 'transport_sent':('transport','sent_bytes','bytes'),
 'wg_received':('wg','received_bytes','bytes'),
 'wg_sent':('wg','sent_bytes','bytes'),
 'wg_peers':('wg','peers','peers'),
 'wg_recent_handshakes':('wg','recent_handshake_peers','peers'),
 'cpu':('host','cpu_ratio','ratio'),
 'memory':('host','memory_used_bytes','bytes')}

DIMS='vpn_scope,vpn_node_id,vpn_component_id,vpn_role,vpn_gateway_id,vpn_link_id,vpn_exit_id,vpn_side,vpn_family'
LABELS={'vpn_role':'role','vpn_gateway_id':'gatewayId','vpn_link_id':'linkId','vpn_exit_id':'exitId','vpn_side':'side','vpn_family':'family'}


def telemetry_scope(controller):
    return hashlib.sha256(json.dumps(controller.model_dump(include={'projectId','applicationId','environmentId','serviceId'}),
        sort_keys=True,separators=(',',':')).encode()).hexdigest()


def read(service,workload,metric,node_id,seconds,step,family,*,queries=None):
    if (metric not in SPECS or type(seconds) is not int or type(step) is not int
            or not 60<=seconds<=86400 or not 15<=step<=3600 or seconds//step>=1000
            or family not in ('all','ipv4','ipv6')):
        raise DomainError('invalid_input','Invalid bounded VPN history request')
    def authority():
        with service.repository.transaction() as records:
            current,_=service._workload(records,workload)
            revision,raw=records.config()
            config=InternetConfiguration.model_validate(raw) if raw else None
            if not config or not config.controller or not config.controller.matches_workload(current):
                raise DomainError('forbidden','Workload is not the assigned VPN application')
            service._catalog_scope(config.controller,records.connection)
            if node_id not in service._required_nodes(config):
                raise DomainError('forbidden','VPS is not assigned to the VPN application')
            # The workload has no general project read capability. This fixed
            # delegation cannot accept another project, scope or query string.
            return revision,telemetry_scope(config.controller),config.controller.projectId
    revision,scope,project=authority()
    group,name,unit=SPECS[metric]
    selector='vpn_scope='+json.dumps(scope)+',vpn_node_id='+json.dumps(node_id)
    if group=='transport':
        measured_family=family if name in ('rtt_ms','loss_ratio') else 'all'
        if measured_family=='all' and name in ('rtt_ms','loss_ratio'):measured_family='ipv4'
        selector+=',vpn_family='+json.dumps(measured_family)
    # Match expiry by the same complete label set and exporter instance before
    # deduplicating replicas. time() is evaluated independently at each step.
    expression=f'max by ({DIMS}) (vpn_{group}_{name}{{{selector}}} and ignoring(vpn_metric) (vpn_snapshot_valid_until{{{selector},vpn_metric="vpn_{group}_{name}"}} > time()))'
    end=int(service.clock());start=end-seconds
    if queries is None:
        from platform_backend.modules.observability.project_queries import ProjectQueries
        queries=ProjectQueries(service.workloads.zones)
    actor=Principal('service:vpn-metric-history',False,grants=(('project',project,('observability.read',)),))
    payload=queries.execute(actor,project,'metrics/range',dict(query=expression,start=start,end=end,step=step))
    if authority()!=(revision,scope,project):
        raise DomainError('conflict','VPN history authority changed during query')
    if (not isinstance(payload,dict) or payload.get('status')!='success' or not isinstance(payload.get('data'),dict)
            or payload['data'].get('resultType')!='matrix' or not isinstance(payload['data'].get('result'),list)
            or len(payload['data']['result'])>64):
        raise DomainError('unavailable','Invalid bounded metric store response')
    series=[]
    for item in payload['data']['result']:
        labels=item.get('metric') if isinstance(item,dict) else None
        values=item.get('values') if isinstance(item,dict) else None
        if (not isinstance(labels,dict) or labels.get('vpn_scope')!=scope or labels.get('vpn_node_id')!=node_id
                or not isinstance(values,list) or len(values)>1000):
            raise DomainError('unavailable','Metric store returned out-of-scope series')
        points=[];previous=None
        for point in values:
            try:
                if not isinstance(point,list) or len(point)!=2 or any(type(v) is bool for v in point):raise ValueError
                stamp,value=map(float,point)
                if (not math.isfinite(stamp) or not math.isfinite(value) or value<0 or not start<=stamp<=end
                        or previous is not None and stamp<=previous):raise ValueError
            except (ValueError,TypeError,OverflowError):
                raise DomainError('unavailable','Metric store returned invalid samples') from None
            points.append([stamp,value]);previous=stamp
        public={new:labels[key] for key,new in LABELS.items() if key in labels}
        if any(not isinstance(v,str) or len(v)>128 for v in public.values()):
            raise DomainError('unavailable','Invalid metric labels')
        series.append(dict(labels=public,points=points))
    return dict(metric=metric,nodeId=node_id,unit=unit,fromAt=start,toAt=end,stepSeconds=step,series=series)
