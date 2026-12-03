"""Owned, synthetic Docker/SSH Unix-socket rehearsal; no production DB access.

Run on the assigned test host as prepare/cleanup with JSON owner/image arguments.
Only a unique labelled container and its marker-owned instance directory can be
removed. A transient systemd timer schedules cleanup if the client exits.
"""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import traceback


def command(*args, check=True):
    result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=30)
    if check and result.returncode:
        raise RuntimeError('Owned QA Docker/systemd command failed')
    return result


def protected():
    ids = command('docker', 'ps', '-q').stdout.split()
    if not ids:
        return {}
    pattern = '{{json .Id}}|{{json .Image}}|{{json .State.Running}}|{{json .State.StartedAt}}'
    result = {}
    for line in command('docker', 'inspect', '--format', pattern, *ids).stdout.splitlines():
        ident, image, running, started = [json.loads(v) for v in line.split('|')]
        result[ident] = dict(image=image, running=running, startedAt=started)
    return result


def main(action, params):
    owner, image = params['owner'], params['image']
    assert set(params) == {'owner', 'image'}
    assert re.fullmatch(r'pg-admin-qa-[0-9]{8}-[a-f0-9]{16}', owner)
    assert re.fullmatch(r'sha256:[a-f0-9]{64}', image)
    work = Path('/var/tmp') / owner
    root = Path('/var/lib/platform-agent/data-runtime/instances') / owner
    assert work.resolve() == work and root.resolve() == root
    assert (work / '.qa-owner').read_text() == owner
    assert work.stat().st_uid == 0 and work.stat().st_mode & 0o777 == 0o700
    scope = json.dumps(params, sort_keys=True)

    def inspect():
        pattern = ('{"id":{{json .Id}},"owner":{{json (index .Config.Labels "platform.postgres.qa")}},'
                   '"running":{{json .State.Running}},"image":{{json .Image}},'
                   '"network":{{json .HostConfig.NetworkMode}},"ports":{{json .HostConfig.PortBindings}}}')
        result = command('docker', 'inspect', '--type', 'container', '--format', pattern, owner, check=False)
        if result.returncode:
            assert not command('docker', 'ps', '-aq', '--filter', 'name=^/' + owner + '$').stdout.strip()
            return None
        row = json.loads(result.stdout)
        assert row['owner'] == owner and row['image'] == image
        return row

    if action == 'prepare':
        assert not (work / 'request.json').exists() and not root.exists()
        assert inspect() is None
        assert command('docker', 'image', 'inspect', '--format', '{{.Id}}', image).stdout.strip() == image
        before = protected()
        (work / 'protected-before.json').write_text(json.dumps(before))
        (work / 'request.json').write_text(scope)
        root.mkdir(mode=0o700)
        (root / '.qa-owner').write_text(owner)
        for name in ('data', 'volume-pg-maintenance'):
            path = root / name
            path.mkdir(mode=0o700)
            os.chown(path, 999, 999)
        script = '''#!/bin/sh
set -eu
if [ ! -s "$PGDATA/PG_VERSION" ]; then
 test -z "$(ls -A "$PGDATA")"
 initdb -D "$PGDATA" -U postgres --encoding=UTF8 --no-locale --auth-local=trust --auth-host=reject --data-checksums >/tmp/qa-init.log
fi
exec postgres -D "$PGDATA" -c listen_addresses= -c unix_socket_directories=/var/run/postgresql -c unix_socket_permissions=0700 -c shared_buffers=16MB -c max_connections=12
'''
        (work / 'start.sh').write_text(script)
        (work / 'start.sh').chmod(0o644)
        command('systemd-run', '--unit=' + owner, '--on-active=300s', '--collect',
                '/usr/bin/python3', str(work / 'scenario.py'), 'cleanup', scope)
        assert command('systemctl', 'is-active', owner + '.timer').stdout.strip() == 'active'
        ident = command('docker', 'run', '-d', '--pull=never', '--name', owner,
            '--label', 'platform.postgres.qa=' + owner, '--network=none', '--read-only',
            '--restart=unless-stopped',
            '--memory=192m', '--cpus=.35', '--pids-limit=128', '--cap-drop=ALL',
            '--security-opt=no-new-privileges', '--user=999:999',
            '--env', 'PGDATA=/var/lib/postgresql/data', '--tmpfs', '/tmp:rw,mode=1777,size=32m',
            '--mount', 'type=bind,src=' + str(root / 'data') + ',dst=/var/lib/postgresql/data',
            '--mount', 'type=bind,src=' + str(root / 'volume-pg-maintenance') + ',dst=/var/run/postgresql',
            '--mount', 'type=bind,src=' + str(work / 'start.sh') + ',dst=/qa-start.sh,readonly',
            '--entrypoint', '/bin/sh', image, '/qa-start.sh').stdout.strip()
        assert re.fullmatch(r'[a-f0-9]{64}', ident)
        (work / 'container-id').write_text(ident)
        row = inspect()
        assert row['id'] == ident and row['network'] == 'none' and not row['ports']
        print(json.dumps(dict(prepared=True, owner=owner, containerId=ident,
            protectedCount=len(before), publishedPorts=False,
            hostSocketPathLength=len(str(root / 'volume-pg-maintenance/.s.PGSQL.5432')))), flush=True)
    elif action == 'fence-stop':
        from platform_cli.postgres_host import capture_container, checked_hba_replace, fence_stop_postgres
        from platform_cli.postgres_source import network_fence_content
        row = inspect()
        assert row and row['id'] == (work / 'container-id').read_text()
        expected = capture_container(row['id'])
        (work / 'captured-postgres.json').write_text(json.dumps(expected))
        sql = "SELECT system_identifier::text FROM pg_control_system()"
        system = command('docker', 'exec', row['id'], 'psql', '-X', '-U', 'postgres', '-d', 'postgres', '-Atqc', sql).stdout.strip()
        plan_hash = hashlib.sha256(owner.encode()).hexdigest()
        hba = root / 'data/pg_hba.conf'
        original = hba.read_bytes()
        desired = network_fence_content(original, plan_hash=plan_hash)
        result = checked_hba_replace(root, expected_hash=hashlib.sha256(original).hexdigest(), desired=desired)
        assert not result['alreadyMatched']
        assert checked_hba_replace(root, expected_hash=hashlib.sha256(original).hexdigest(), desired=desired)['alreadyMatched']
        assert command('docker', 'exec', row['id'], 'psql', '-X', '-U', 'postgres', '-d', 'postgres', '-Atqc', 'SELECT pg_reload_conf()').stdout.strip() == 't'
        (root / 'fence').write_text('41000003')
        (root / 'fence').chmod(0o600)
        proof = fence_stop_postgres(root, expected, plan_hash=plan_hash,
            operation_key=hashlib.sha256((owner+':stop').encode()).hexdigest(), cluster_generation=41,
            expected_fence=41000003, system_identifier=system, expected_timeline=1, qa_owner=owner)
        assert proof['nativeFence'] == 42000000 and proof['restartDisabled'] and not inspect()['running']
        assert hba.stat().st_uid == 999 and hba.stat().st_mode & 0o777 == 0o600
        print(json.dumps(dict(fenceStopVerified=True, hbaCasVerified=True, proof=proof)), flush=True)
    elif action == 'restart':
        assert (work / 'request.json').read_text() == scope
        row = inspect()
        assert row and row['id'] == (work / 'container-id').read_text()
        command('docker', 'restart', '--time=15', row['id'])
        assert inspect()['id'] == row['id']
        print(json.dumps(dict(restarted=True, containerId=row['id'])), flush=True)
    elif action == 'cleanup':
        with (work / 'cleanup.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            request = work / 'request.json'
            assert not request.exists() or request.read_text() == scope
            row = inspect()
            if row:
                known = work / 'container-id'
                assert not known.exists() or known.read_text() == row['id']
                command('docker', 'rm', '-f', row['id'])
            assert inspect() is None
            # Includes only this run's labelled, read-only control inspectors.
            helpers = command('docker', 'ps', '-aq', '--no-trunc', '--filter', 'label=platform.postgres.qa='+owner).stdout.split()
            for ident in helpers:
                value = json.loads(command('docker', 'inspect', '--type', 'container', ident).stdout)[0]
                assert value['Config']['Labels']['platform.postgres.qa'] == owner and value['Image'] == image
                assert value['Config']['Labels']['platform.postgres.move'] == hashlib.sha256(owner.encode()).hexdigest()
                assert value['Config']['Entrypoint'] == ['pg_controldata'] and value['HostConfig']['ReadonlyRootfs']
                command('docker', 'rm', '-f', '-v', ident)
            assert not command('docker', 'ps', '-aq', '--filter', 'label=platform.postgres.qa='+owner).stdout.strip()
            if root.exists():
                assert root.resolve() == root and root.stat().st_uid == 0
                assert (root / '.qa-owner').read_text() == owner
                shutil.rmtree(root)
            assert not root.exists()
            command('systemctl', 'stop', owner + '.timer', check=False)
            before_path = work / 'protected-before.json'
            before = json.loads(before_path.read_text()) if before_path.exists() else {}
            after = protected()
            result = dict(cleanupVerified=True, containerAbsent=True, nativeRootAbsent=True,
                          protectedContainersUnchanged=all(after.get(k) == v for k, v in before.items()),
                          protectedCount=len(before), owner=owner)
            (work / 'cleanup-result.json').write_text(json.dumps(result))
            print(json.dumps(result), flush=True)
    else:
        raise ValueError('Unknown QA action')


if __name__ == '__main__':
    params = json.loads(sys.argv[2])
    assert re.fullmatch(r'pg-admin-qa-[0-9]{8}-[a-f0-9]{16}', params['owner'])
    # Cleanup must not overtake an in-flight prepare/restart after an SSH
    # observation timeout. Every action, including the timer, uses this lock.
    with (Path('/var/tmp') / params['owner'] / 'action.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            main(sys.argv[1], params)
        except Exception as error:
            safe_message = str(error) if type(error).__name__ in ('HostActionError', 'RuntimeFenceError') else 'Owned QA action failed'
            report = dict(action=sys.argv[1], errorType=type(error).__name__, message=safe_message,
                          stack=[dict(file=Path(f.filename).name, function=f.name, line=f.lineno)
                                 for f in traceback.extract_tb(error.__traceback__)])
            (Path('/var/tmp') / params['owner'] / 'action-error.json').write_text(json.dumps(report))
            raise
