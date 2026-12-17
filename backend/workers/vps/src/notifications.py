"""Reload only the managed Telegram integration; preserve every other receiver."""

import json

from platform_backend.infrastructure.execution import checkpoint
from platform_backend.modules.observability.monitoring_repository import telegram_sites
from platform_backend.modules.observability.recovery_staging import (
    is_staged,
    staged_operation,
)
from platform_backend.modules.observability.repository import MonitoringRepository
from platform_backend.modules.observability.service import scoped_job
from platform_backend.modules.vps.service import authorize_queued_command

from .jobs import CommandJob
from .monitoring_bundle import telegram_config

PROGRAM = r"""
import base64,json,os,pathlib,re,subprocess,sys,time,urllib.request
zone,site,enabled,template=sys.argv[1:]
assert re.fullmatch(r'obs_[a-f0-9]{32}',zone)
assert site in ('primary','recovery')
instance='obs-mon-'+zone+('-recovery' if site=='recovery' else '')
assert enabled in ('true','false')
template=json.loads(template)
assert isinstance(template,list) and len(template)==1
ids=subprocess.check_output(['docker','ps','-q','--filter','label=com.docker.compose.service=alertmanager'],timeout=30).decode().split()
matches=[]
for identity in ids:
    row=json.loads(subprocess.check_output(['docker','inspect',identity],timeout=30))[0]
    for mount in row['Mounts']:
        path=pathlib.Path(mount['Source'])
        if (mount['Destination']=='/etc/monitoring/alertmanager.json'
                and path.parent.name==instance):
            matches.append((identity,path))
assert len(matches)==1,'Managed Alertmanager not found'
identity,path=matches[0]
assert path.is_file() and not path.is_symlink()
before=path.read_bytes()
config=json.loads(before)
receivers=[r for r in config['receivers'] if r['name']=='telegram']
assert len(receivers)==1,'Managed Telegram receiver not found'
if enabled=='true':
    receivers[0]['telegram_configs']=template
else:
    receivers[0].pop('telegram_configs',None)
expected=sum(bool(r.get('telegram_configs')) for r in config['receivers'])
def command(argv):
    result=subprocess.run(argv,capture_output=True,timeout=30)
    assert result.returncode==0,'Alertmanager control command failed'
def write(raw):
    descriptor=os.open(path,os.O_WRONLY|os.O_TRUNC|os.O_NOFOLLOW)
    with os.fdopen(descriptor,'wb') as stream:
        stream.write(raw);stream.flush();os.fsync(stream.fileno())
auth='Basic '+base64.b64encode(('platform:'+(path.parent/'web-password').read_text()).encode()).decode()
port=None
row=json.loads(subprocess.check_output(['docker','inspect',identity],timeout=30))[0]
bindings=row['NetworkSettings']['Ports']['9093/tcp']
assert len(bindings)==1
binding=bindings[0]
assert binding['HostIp'].startswith('10.77.') and int(binding['HostPort'])==19093
url='http://'+binding['HostIp']+':19093/api/v2/status'
try:
    write(json.dumps(config).encode())
    command(['docker','exec',identity,'amtool','check-config','/etc/monitoring/alertmanager.json'])
    command(['docker','kill','--signal=HUP',identity])
    for attempt in range(20):
        request=urllib.request.Request(url,headers={'Authorization':auth})
        with urllib.request.urlopen(request,timeout=10) as response:
            loaded=json.load(response)['config']['original']
        if len(re.findall(r'(?m)^\s+telegram_configs:',loaded))==expected:
            break
        time.sleep(.5)
    else:
        raise RuntimeError('Telegram delivery state not applied')
except BaseException:
    write(before)
    subprocess.run(['docker','kill','--signal=HUP',identity],capture_output=True,timeout=30)
    raise
print(json.dumps({'telegramEnabled':enabled=='true','otherIntegrationsUnchanged':True,
    'metricsAndAlertEvaluationUnchanged':True,'containerRestarted':False}))
"""


@scoped_job
def set_telegram_delivery(store, job, *, client_factory):
    request = json.loads(job["input"])
    if is_staged(store, request["zoneId"], before_execution=True):
        return staged_operation(request["zoneId"])
    repository = MonitoringRepository(store)
    config = repository.get(request["zoneId"])
    if config is None or config.telegramRevision != request["revision"]:
        return {"superseded": True}
    with store.engine.connect() as connection:
        targets = telegram_sites(connection, config)
    if targets.get(job["host_id"]) != request.get("site", "primary"):
        raise ValueError("Notification operation targets another monitoring VPS")
    if config.telegramEnabled and config.telegramTokenSecretRef:
        # Send no credential via the generic command API. After the queued
        # actor passes live authorization, reconcile the private native bundle.
        checkpoint()
        authorize_queued_command(store, job)
        if not repository.authorize_telegram_enable(config.zoneId, request["revision"]):
            return {"superseded": True}
        return {"authorized": True, "revision": request["revision"]}
    payload = {
        "argv": [
            "python3",
            "-c",
            PROGRAM,
            config.zoneId,
            request.get("site", "primary"),
            "true" if config.telegramEnabled else "false",
            json.dumps(telegram_config()["receivers"][0]["telegram_configs"]),
        ],
        "timeoutSeconds": 180,
        "maxOutputBytes": 4096,
    }
    try:
        result = CommandJob(client_factory, "/v1/commands")(
            store, {**job, "input": json.dumps(payload)}
        )
    except Exception as error:
        repository.telegram_result(
            config.zoneId,
            request["revision"],
            type(error).__name__,
            host=job["host_id"],
        )
        raise
    repository.telegram_result(config.zoneId, request["revision"], host=job["host_id"])
    return {
        "telegramEnabled": config.telegramEnabled,
        "revision": request["revision"],
        "commandId": result.get("id", job["id"]),
    }
