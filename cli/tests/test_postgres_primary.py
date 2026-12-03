import json
import pytest
from platform_cli.client import ClientError
from platform_cli.postgres_primary import promoted_primary_bundle


def files():
    return {'compose.json':json.dumps({'services':{'postgres':{
        'image':'sha256:'+'1'*64,'command':['postgres','-c','port=5432'],
        'ports':['10.77.0.4:28600:5432'],'cpus':1,'mem_limit':1024**3,
        'labels':{'platform.data.instance':'qa-primary'},'logging':{'driver':'json-file'},
        'environment':{'POSTGRES_PASSWORD_FILE':'/config/postgres.pass'},
        'healthcheck':{'test':['CMD-SHELL','pg_isready'],'interval':'5s'},
        'volumes':['@ROOT@/data:/var/lib/postgresql/data','@ROOT@/snapshots:/snapshots',
            '@ROOT@/postgres.pass:/config/postgres.pass:ro','@ROOT@/pgpass:/config/pgpass:ro']}}}),
        'postgres.pass':'synthetic-test-password','pgpass':'*:*:*:postgres:synthetic-test-password\n'}


def render(**kwargs):
    args=dict(files=files(),system_identifier='7708026981054193700',source_timeline=1,promoted_timeline=2)
    args.update(kwargs);return promoted_primary_bundle(**args)


@pytest.mark.parametrize('key,value',[
    ('system_identifier','1\nexec true'),('system_identifier','0'),('system_identifier',str(2**64)),
    ('system_identifier',123),('source_timeline',0),('source_timeline',2),
    ('promoted_timeline',1),('promoted_timeline',True),('promoted_timeline',2**32),
])
def test_invalid_identity_or_unpromoted_timeline_is_rejected(key,value):
    with pytest.raises(ClientError):render(**{key:value})


@pytest.mark.parametrize('field,value',[
    ('image','postgres:17'),('ports',['0.0.0.0:28600:5432']),('ports',['127.0.0.1:28600:5432']),
    ('ports',['8.8.8.8:28600:5432']),('ports',[]),('ports',['10.77.0.4:28600:9999']),
    ('entrypoint',['/custom-init']),('command',['sh','-c','postgres']),('command',[]),
    ('user','0'),('environment',{'PGDATA':'/elsewhere'}),('volumes',[]),
])
def test_unknown_or_incomplete_managed_bundle_is_rejected(field,value):
    base=files();c=json.loads(base['compose.json']);c['services']['postgres'][field]=value;base['compose.json']=json.dumps(c)
    with pytest.raises(ClientError):render(files=base)


def test_managed_backup_credentials_labels_resources_and_postgres_arguments_are_retained():
    original=files();before=json.loads(original['compose.json'])['services']['postgres'];result=render(files=original)
    after=json.loads(result['compose.json'])['services']['postgres']
    assert original==files() # Do not mutate caller-owned bundle or credentials.
    assert result['pgpass']==original['pgpass'] and result['postgres.pass']==original['postgres.pass']
    for key in ('command','image','ports','labels','logging','cpus','mem_limit'):assert after[key]==before[key]
    assert all(v in after['volumes'] for v in before['volumes'])
    assert after['user']=='999:999' and after['healthcheck']['interval']=='5s'
