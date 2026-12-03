"""Opt-in real PG17 promotion/restart test on owned Docker tmpfs volumes.

Read JSON parameters from stdin. Never connect to a production database. No port
is published. The renderer image supplies Python/httpx, with no network or
runtime credentials; its application entrypoint is never invoked.
"""
import hashlib
import json
import re
import signal
import subprocess
import sys
import time
from pathlib import Path


def remaining_owned_resources(owner):
    if not re.fullmatch(r'pg-primary-qa-[a-f0-9]{12}',owner):raise ValueError('Invalid QA owner')
    prefixes={'containers':['docker','ps','-aq'],'volumes':['docker','volume','ls','-q'],
              'networks':['docker','network','ls','-q']}
    return {kind:subprocess.check_output([*args,'--filter','label=platform.postgres.qa='+owner],text=True,timeout=15).splitlines()
            for kind,args in prefixes.items()}


def main(p):
    owner=p['owner'];assert re.fullmatch(r'pg-primary-qa-[a-f0-9]{12}',owner)
    root=Path(p['root']);assert root.is_dir() and (root/'owner').read_text()==owner
    image=p['postgresImage'];renderer=p['rendererImage']
    assert all(re.fullmatch(r'sha256:[a-f0-9]{64}',s) for s in (image,renderer))
    net=owner+'-net';volumes=[];containers=[];network=False;checks={};result={};phase='setup'
    primary=owner+'-old';standby=owner+'-standby';active=owner+'-new'
    def phase_marker(name):
        (root/'progress.json').write_text(json.dumps({'owner':owner,'phase':name,'at':time.time()})+'\n');return name
    def cmd(*args,timeout=30,stdin=None,check=True):
        io_args={'input':stdin} if stdin is not None else {'stdin':subprocess.DEVNULL}
        value=subprocess.run(args,**io_args,capture_output=True,text=True,timeout=timeout)
        if check and value.returncode:raise RuntimeError('QA command failed: '+':'.join(args[:2])+':'+str(value.returncode))
        return value.stdout.strip() if check else value
    def owned(name):
        labels=json.loads(cmd('docker','inspect','--format','{{json .Config.Labels}}',name))
        assert labels.get('platform.postgres.qa')==owner
    def run(name,*args,detach=True):
        assert not cmd('docker','ps','-aq','--filter','name=^/'+name+'$')
        containers.append(name)
        return cmd('docker','run',*(('-d',) if detach else ()), '--pull=never','--name',name,
            '--label','platform.postgres.qa='+owner,'--network',net,'--memory=512m','--cpus=.5',
            '--pids-limit=128','--cap-drop=ALL','--security-opt=no-new-privileges',*args,timeout=45)
    def sql(name,query):
        return cmd('docker','exec','-i',name,'psql','-h','127.0.0.1','-U','postgres','-d','postgres','-Atq','-v','ON_ERROR_STOP=1',stdin=query,timeout=10)
    def until(fetch,predicate,timeout=25):
        end=time.monotonic()+timeout
        while True:
            try:
                value=fetch()
                if predicate(value):return value
            except (RuntimeError,subprocess.TimeoutExpired):pass
            assert time.monotonic()<end,'QA readiness deadline'
            time.sleep(.2)
    def volume(suffix):
        name=owner+'-'+suffix
        assert not cmd('docker','volume','ls','-q','--filter','name=^'+name+'$')
        cmd('docker','volume','create','--label','platform.postgres.qa='+owner,
            '--driver','local','--opt','type=tmpfs','--opt','device=tmpfs',
            '--opt','o=size=192m,uid=999,gid=999,mode=0700',name)
        volumes.append(name);return name
    def bundle(system,timeline):
        args=dict(files=p['baseFiles'],system_identifier=system,source_timeline=1,promoted_timeline=timeline)
        program="import sys,json;sys.path.insert(0,'/qa');from platform_cli.postgres_primary import promoted_primary_bundle;print(json.dumps(promoted_primary_bundle(**json.load(sys.stdin))))"
        name=owner+'-render-'+str(len(containers));containers.append(name)
        # --rm owns removal. Never race it with a second docker rm in finally,
        # and never reuse a name while asynchronous daemon removal can continue.
        text=cmd('docker','run','--rm','--pull=never','-i','--name',name,
            '--label','platform.postgres.qa='+owner,'--network','none','--read-only',
            '--memory=128m','--cpus=.25','--cap-drop=ALL','--security-opt=no-new-privileges',
            '--mount','type=bind,src='+str(root)+',dst=/qa,readonly','--entrypoint','python',renderer,
            '-c',program,stdin=json.dumps(args))
        return json.loads(text)
    def metadata_check(mode,system):
        name=owner+'-metadata-'+mode;containers.append(name)
        path=root/('metadata-'+mode+'.log')
        args=['docker','run','--rm','--pull=never','--name',name,
            '--label','platform.postgres.qa='+owner,'--network',net,'--memory=768m','--cpus=.5',
            '--pids-limit=128','--cap-drop=ALL','--security-opt=no-new-privileges','--read-only',
            '--tmpfs','/tmp:rw,mode=1777,size=256m',
            '--mount','type=bind,src='+str(root)+',dst=/qa,readonly',
            '--env','PYTHONPATH=/qa/site:/qa/imports:/qa/source:/qa/source/cli/src',
            '--env','PYTEST_DISABLE_PLUGIN_AUTOLOAD=1','--env','PLATFORM_PROMOTED_QA_DATABASE_URL=postgresql+psycopg://postgres@qa-promoted/postgres',
            '--entrypoint','python',renderer,'/qa/metadata-check.py',mode,system]
        with path.open('w') as stream:
            r=subprocess.run(args,stdin=subprocess.DEVNULL,stdout=stream,stderr=stream,timeout=150)
        checks['metadata-'+mode+'-exitCode']=r.returncode
        assert r.returncode==0,'Metadata '+mode+' failed; inspect owned QA log'
        if mode=='adoption-suite':assert 'METADATA_QA_EXIT=0' in path.read_text().splitlines()
        checks['metadata-'+mode]=True
    def retained_args(v,script):
        return ('--user','999:999','--env','PGDATA=/var/lib/postgresql/data',
                '--mount','type=volume,src='+v+',dst=/var/lib/postgresql/data',
                '--mount','type=bind,src='+str(script)+',dst=/config/promoted-primary.sh,readonly',
                '--entrypoint','/bin/sh',image,'/config/promoted-primary.sh',*json.loads(p['baseFiles']['compose.json'])['services']['postgres']['command'])
    def reject(suffix,v,b,reason):
        path=root/(suffix+'.sh');path.write_text(b['promoted-primary.sh']);path.chmod(0o644)
        name=owner+'-'+suffix;run(name,*retained_args(v,path))
        code=cmd('docker','wait',name,timeout=10);logs=cmd('docker','logs',name,check=False)
        assert code=='78' and reason in logs.stderr.splitlines(),(suffix,code)
        checks[suffix]=True
    signal.signal(signal.SIGALRM,lambda *_: (_ for _ in ()).throw(TimeoutError('QA global deadline')))
    scenario_seconds=600 if p.get('metadataTests') else 350
    signal.alarm(scenario_seconds)
    try:
        for ident in (image,renderer):assert cmd('docker','image','inspect','--format','{{.Id}}',ident)==ident
        cmd('docker','network','create','--internal','--label','platform.postgres.qa='+owner,net);network=True
        phase=phase_marker('create-volumes');source=volume('source');replica=volume('replica');empty=volume('empty')
        # A local tmpfs volume is erased when its last mount disappears. Keep
        # all QA data mounted across seeding, role changes and restart tests.
        run(owner+'-keep','--user','999:999',
            '--mount','type=volume,src='+source+',dst=/var/lib/postgresql/data',
            '--mount','type=volume,src='+replica+',dst=/keep/replica',
            '--mount','type=volume,src='+empty+',dst=/keep/empty',
            '--entrypoint','sleep',image,str(scenario_seconds+60))
        phase=phase_marker('start-primary')
        run(primary,'--network-alias','qa-primary','--user','999:999',
            '--env','PGDATA=/var/lib/postgresql/data','--env','POSTGRES_HOST_AUTH_METHOD=trust',
            '--mount','type=volume,src='+source+',dst=/var/lib/postgresql/data',image)
        until(lambda:sql(primary,'SELECT 1'),lambda x:x=='1')
        cmd('docker','exec',primary,'sh','-eu','-c',
            'printf "\\nhost replication postgres 0.0.0.0/0 trust\\n" >> "$PGDATA/pg_hba.conf"')
        assert sql(primary,'SELECT pg_reload_conf()')=='t'
        sql(primary,'CREATE TABLE acceptance(id integer PRIMARY KEY);INSERT INTO acceptance SELECT generate_series(1,100);')
        system=sql(primary,'SELECT system_identifier::text FROM pg_control_system()')
        phase=phase_marker('basebackup')
        run(owner+'-seed','--user','999:999','--mount','type=volume,src='+replica+',dst=/var/lib/postgresql/data',
            '--entrypoint','/bin/sh',image,'-eu','-c','chmod 700 /var/lib/postgresql/data; exec pg_basebackup -D /var/lib/postgresql/data -h qa-primary -U postgres -R --wal-method=stream',detach=False)
        phase=phase_marker('start-standby')
        run(standby,*(['--network-alias','qa-promoted'] if p.get('metadataOnly') else []),'--network-alias','qa-standby','--user','999:999','--env','PGDATA=/var/lib/postgresql/data',
            '--mount','type=volume,src='+replica+',dst=/var/lib/postgresql/data',
            '--entrypoint','postgres',image,'-c','shared_buffers=32MB')
        until(lambda:sql(standby,'SELECT pg_is_in_recovery()'),lambda x:x=='t')
        if p.get('metadataOnly'):
            phase=phase_marker('metadata-standby-reject');metadata_check('standby-reject',system)
            sql(primary,'INSERT INTO acceptance SELECT generate_series(101,200);')
            target=sql(primary,'SELECT pg_current_wal_flush_lsn()');assert re.fullmatch(r'[0-9A-F]+/[0-9A-F]+',target)
            cmd('docker','update','--restart=no',primary);cmd('docker','stop','-t','15',primary)
            until(lambda:sql(standby,"SELECT pg_last_wal_replay_lsn()>='"+target+"'::pg_lsn"),lambda x:x=='t')
            assert sql(standby,'SELECT pg_promote(true,10)')=='t';sql(standby,'CHECKPOINT;')
            assert sql(standby,'SELECT timeline_id FROM pg_control_checkpoint()')=='2'
            assert sql(standby,'SELECT count(*) FROM acceptance')=='200'
            phase=phase_marker('metadata-adoption-suite');metadata_check('adoption-suite',system)
            assert cmd('docker','inspect','--format','{{.State.Running}}',primary)=='false'
            result={'passed':True,'scope':'Promoted catalog adoption only; retained startup and promotion barrier have separate R5/R6 evidence',
                'checks':checks,'timeline':2,'productionDatabaseUsed':False,'publishedPorts':False,'owner':owner}
        else:
            phase=phase_marker('render-bundle')
            if p.get('metadataTests'):metadata_check('standby-reject',system)
            b=bundle(system,2);checks['rendererImportIsCandidateSource']=True
            checks['renderedScriptSha256']=hashlib.sha256(b['promoted-primary.sh'].encode()).hexdigest()
            phase=phase_marker('reject-unpromoted');reject('still-standby',replica,b,'standby-not-promoted')
            phase=phase_marker('reject-empty');reject('empty',empty,b,'retained-volume-missing')
            sql(primary,'INSERT INTO acceptance SELECT generate_series(101,200);')
            phase=phase_marker('freeze-and-replay');target=sql(primary,'SELECT pg_current_wal_flush_lsn()');assert re.fullmatch(r'[0-9A-F]+/[0-9A-F]+',target)
            cmd('docker','update','--restart=no',primary);cmd('docker','stop','-t','15',primary)
            state=json.loads(cmd('docker','inspect','--format','{{json .State}}',primary));assert not state['Running']
            until(lambda:sql(standby,"SELECT pg_last_wal_replay_lsn()>='"+target+"'::pg_lsn"),lambda x:x=='t')
            assert sql(standby,'SELECT count(*) FROM acceptance')=='200';checks['allCommittedRowsReplayedBeforePromotion']=True
            phase=phase_marker('promote-with-lost-reply')
            sys.path.insert(0,str(root))
            from platform_cli.postgres_promotion import PromotionBarrier,PromotionError
            private=root/'journal';private.mkdir(mode=0o700)
            plan_hash=hashlib.sha256(json.dumps({'owner':owner,'source':primary,'target':active},sort_keys=True).encode()).hexdigest()
            journal_args=dict(plan_hash=plan_hash,system_identifier=system,source_timeline=1)
            barrier=PromotionBarrier(private/'promotion.json',**journal_args)
            def lost_reply():
                assert json.loads((private/'promotion.json').read_text())['phase']=='requested'
                assert sql(standby,'SELECT pg_promote(true,10)')=='t'
                raise TimeoutError('Injected lost response after real PostgreSQL promotion')
            try:barrier.request(lost_reply)
            except TimeoutError:checks['realPromotionReplyLossInjected']=True
            else:raise AssertionError('Expected injected reply loss')
            reopened=PromotionBarrier(private/'promotion.json',**journal_args);attempts=[]
            for action in (reopened.request,reopened.restore_source):
                try:action(lambda:attempts.append('unsafe-replay-or-restore'))
                except PromotionError:pass
                else:raise AssertionError('Unsafe repeat accepted')
            assert not attempts and reopened.state()['phase']=='requested'
            checks['unknownOutcomeDoesNotReplayOrRestoreSource']=True
            sql(standby,'CHECKPOINT;')
            timeline=int(sql(standby,'SELECT timeline_id FROM pg_control_checkpoint()'));assert timeline==2
            reopened.confirm(system_identifier=system,in_recovery=sql(standby,'SELECT pg_is_in_recovery()')=='t',timeline=timeline)
            assert reopened.state()['phase']=='promoted'
            checks['promotionRecoveredByFreshInspection']=True
            assert sql(standby,'SELECT system_identifier::text FROM pg_control_system()')==system
            cmd('docker','stop','-t','15',standby)
            phase=phase_marker('reject-identity');reject('wrong-system',replica,bundle(str(int(system)+1),2),'retained-volume-identity-mismatch')
            phase=phase_marker('reject-timeline');reject('wrong-timeline',replica,bundle(system,3),'promoted-timeline-mismatch')
            path=root/'promoted-primary.sh';path.write_text(b['promoted-primary.sh']);path.chmod(0o644)
            phase=phase_marker('start-promoted');run(active,'--network-alias','qa-promoted',*retained_args(replica,path))
            until(lambda:sql(active,'SELECT NOT pg_is_in_recovery()'),lambda x:x=='t')
            assert sql(active,'SELECT count(*) FROM acceptance')=='200'
            sql(active,'INSERT INTO acceptance VALUES(201);')
            phase=phase_marker('restart-promoted');cmd('docker','restart','-t','15',active)
            until(lambda:sql(active,'SELECT count(*) FROM acceptance'),lambda x:x=='201')
            assert sql(active,'SELECT NOT pg_is_in_recovery()')=='t';checks['promotedRuntimeRestartRetainsNewWrites']=True
            if p.get('metadataTests'):
                phase=phase_marker('metadata-adoption-suite');metadata_check('adoption-suite',system)
            assert cmd('docker','inspect','--format','{{.State.Running}}',primary)=='false'
            checks['oldPrimaryRemainedStopped']=True
            result={'passed':True,'checks':checks,'timeline':timeline,'productionDatabaseUsed':False,
                    'publishedPorts':False,'postgresImage':image,'rendererImage':renderer,'owner':owner}
    except Exception as error:
        result={'passed':False,'failureType':type(error).__name__,'phase':phase,'error':str(error),'checks':checks,'owner':owner,'diagnostics':{}}
        for name in dict.fromkeys(containers):
            if cmd('docker','ps','-aq','--filter','name=^/'+name+'$'):
                owned(name);v=cmd('docker','logs','--tail','20',name,check=False);result['diagnostics'][name]={'stdout':v.stdout[-3000:],'stderr':v.stderr[-3000:]}
    finally:
        signal.alarm(0);errors=[]
        for name in reversed(list(dict.fromkeys(containers))):
            if cmd('docker','ps','-aq','--filter','name=^/'+name+'$'):
                try:owned(name);cmd('docker','rm','-f','-v',name)
                except Exception:errors.append('container:'+name)
        for name in reversed(volumes):
            try:
                labels=json.loads(cmd('docker','volume','inspect','--format','{{json .Labels}}',name))
                assert labels.get('platform.postgres.qa')==owner;cmd('docker','volume','rm',name)
            except Exception:errors.append('volume:'+name)
        if network:
            try:
                labels=json.loads(cmd('docker','network','inspect','--format','{{json .Labels}}',net))
                assert labels.get('platform.postgres.qa')==owner;cmd('docker','network','rm',net)
            except Exception:errors.append('network:'+net)
        try:
            remaining=remaining_owned_resources(owner)
            leftovers=[kind+':'+ident for kind,values in remaining.items() for ident in values]
        except Exception as error:
            remaining=None;leftovers=['postcondition:'+type(error).__name__]
        result.update(cleanupVerified=not leftovers,cleanupErrors=leftovers,
            cleanupAttemptErrors=errors,remainingOwnedResources=remaining,finishedAt=time.time())
    (root/'result.json').write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result))
    return 0 if result.get('passed') and result['cleanupVerified'] else 1


if __name__=='__main__':raise SystemExit(main(json.load(sys.stdin)))
