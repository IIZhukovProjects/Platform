"""Opt-in native PostgreSQL test; owns two disposable loopback-only clusters.

PLATFORM_QA_PG_BIN must explicitly name the bin directory. This never uses a
running local or remote PostgreSQL service, and never modifies a system config.
"""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import time

import pytest

from platform_cli.postgres_source import SourceFenceError, network_fence_content, quiesce_source
from platform_cli.postgres_promotion import PromotionBarrier, PromotionError
from platform_cli.postgres_runtime import source_runtime_fence, retired_standby_fence
from platform_cli.postgres_volume import adopt_retained_volume
from platform_cli.postgres_primary import maintenance_primary_payload
from platform_cli.postgres_socket import forward_admin_socket
from platform_cli.postgres_cutover import CutoverJournal, STEPS


pytestmark = pytest.mark.skipif(not os.environ.get('PLATFORM_QA_PG_BIN'), reason='explicit disposable PostgreSQL opt-in required')


@pytest.fixture
def clusters():
    import psycopg

    binary = Path(os.environ['PLATFORM_QA_PG_BIN'])

    def run(name, *args):
        return subprocess.run([str(binary / name), *map(str, args)], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=30, check=True,
                              env={**os.environ, 'LC_ALL': 'C'}).stdout

    def free_port():
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            return sock.getsockname()[1]

    with tempfile.TemporaryDirectory(prefix='pg-fence-', dir='/private/tmp') as directory:
        root = Path(directory)
        primary = root / 'data-runtime' / 'instances' / 'source' / 'data'
        primary.parent.mkdir(parents=True, mode=0o700)
        standby = root / 'data-runtime' / 'instances' / 'qa-postgres-standby' / 'data'
        standby.parent.mkdir(parents=True, mode=0o700)
        port, replica_port = free_port(), free_port()
        while replica_port == port:
            replica_port = free_port()
        started = []
        clients = []
        try:
            run('initdb', '-D', primary, '-U', 'postgres', '-A', 'trust', '--no-locale', '--encoding=UTF8')
            (primary / 'postgresql.conf').write_text(
                f"listen_addresses='127.0.0.1'\nport={port}\nunix_socket_directories='{root}'\n"
                "shared_buffers=16MB\nmax_connections=16\nmax_prepared_transactions=2\n")
            with (primary / 'pg_hba.conf').open('a') as stream:
                stream.write('\nhost replication postgres 127.0.0.1/32 trust\n')
            # Register cleanup before start: a startup reply timeout is ambiguous.
            started.append(primary)
            run('pg_ctl', '-D', primary, '-l', root / 'primary.log', '-w', '-t', '15', 'start')
            admin = psycopg.connect(host='127.0.0.1', port=port, user='postgres', dbname='postgres',
                                     connect_timeout=3, autocommit=True)
            clients.append(admin)
            admin.execute('CREATE ROLE platform LOGIN')
            admin.execute('CREATE TABLE acceptance (id int primary key)')
            admin.execute('GRANT SELECT,INSERT ON acceptance TO platform')
            run('pg_basebackup', '-D', standby, '-h', '127.0.0.1', '-p', port, '-U', 'postgres', '-R', '--wal-method=stream')
            with (standby / 'postgresql.auto.conf').open('a') as stream:
                stream.write(f"\nprimary_conninfo='host=127.0.0.1 port={port} user=postgres application_name=fence-qa'\n")
            started.append(standby)
            run('pg_ctl', '-D', standby, '-l', root / 'standby.log', '-o', f'-p {replica_port}', '-w', '-t', '15', 'start')
            end = time.monotonic() + 10
            while admin.execute("SELECT count(*) FROM pg_stat_replication WHERE application_name='fence-qa' AND state='streaming'").fetchone()[0] != 1:
                assert time.monotonic() < end
                time.sleep(.05)
            identity = admin.execute('SELECT system_identifier::text,timeline_id FROM pg_control_system(),pg_control_checkpoint()').fetchone()

            def application():
                c = psycopg.connect(host='127.0.0.1', port=port, user='platform', dbname='postgres',
                                     connect_timeout=2, autocommit=True)
                clients.append(c)
                return c

            def rejected():
                try:
                    with application():
                        return False
                except psycopg.OperationalError as error:
                    # libpq connect errors do not consistently expose sqlstate.
                    return 'pg_hba.conf rejects connection' in str(error)

            yield dict(admin=admin, application=application, rejected=rejected, primary=primary,
                       port=port, replica_port=replica_port, clients=clients,
                       system_identifier=identity[0], source_timeline=identity[1],
                       root=root, standby=standby, run=run, started=started, binary=binary)
        finally:
            for client in clients:
                client.close()
            errors = []
            for data in reversed(started):
                # Only this fixture's initialized paths may be stopped.
                result = subprocess.run([str(binary / 'pg_ctl'), '-D', str(data), '-m', 'fast', '-w', '-t', '15', 'stop'],
                                        stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
                if result.returncode and (data / 'postmaster.pid').exists():
                    errors.append(str(data))
            assert not errors, 'Owned PostgreSQL cleanup incomplete'


def install(c):
    path = c['primary'] / 'pg_hba.conf'
    raw = network_fence_content(path.read_bytes(), plan_hash='a' * 64)
    path.write_bytes(raw)
    return sha256(raw).hexdigest()


def fence(c, **overrides):
    args = dict(system_identifier=c['system_identifier'], source_timeline=c['source_timeline'],
                fenced_hba_hash=install(c), replication_peer_address='127.0.0.1',
                standby_application='fence-qa', probe_rejected=c['rejected'])
    return quiesce_source(c['admin'], **{**args, **overrides})


def test_fences_network_drains_old_writers_and_keeps_physical_replication(clusters):
    import psycopg

    c = clusters
    writer = c['application']()
    writer.execute('INSERT INTO acceptance VALUES (1)')
    writer.execute('BEGIN')
    writer.execute('INSERT INTO acceptance VALUES (2)')
    result = fence(c)
    assert result['networkFenceVerified'] is True
    assert result['sourceStopped'] is False and result['nativeRuntimeFenced'] is False
    assert c['rejected']()
    with pytest.raises(psycopg.Error):
        writer.execute('INSERT INTO acceptance VALUES (3)')
    # Physical replication can establish a NEW connection, not just retain one.
    with psycopg.connect(host='127.0.0.1', port=c['port'], user='postgres', replication='true',
                        autocommit=True, connect_timeout=2) as replication:
        system = replication.execute('IDENTIFY_SYSTEM').fetchone()[0]
        assert (system.decode() if isinstance(system, bytes) else system) == c['system_identifier']
    # WAL reaches the actual standby with the old source fenced.
    with psycopg.connect(host='127.0.0.1', port=c['replica_port'], user='postgres', dbname='postgres',
                        connect_timeout=2, autocommit=True) as standby:
        end = time.monotonic() + 10
        while not standby.execute('SELECT pg_last_wal_replay_lsn()>=%s::pg_lsn', (result['writerFenceFlushLsn'],)).fetchone()[0]:
            assert time.monotonic() < end
            time.sleep(.05)
        assert standby.execute('SELECT * FROM acceptance').fetchall() == [(1,)]


@pytest.mark.parametrize('cancel_checkpoint', [False, True])
def test_slow_checkpoint_has_maintenance_budget_and_restores_query_timeout(clusters, cancel_checkpoint):
    import psycopg

    c = clusters
    raw = c['admin']

    class SlowCheckpoint:
        autocommit = True
        calls = 0

        def execute(self, sql, *args):
            if sql == 'CHECKPOINT':
                self.calls += 1
                if cancel_checkpoint:
                    # A real server-side cancellation still propagates; there
                    # is no hidden checkpoint retry or promotion after failure.
                    raw.execute("SET statement_timeout='5ms'")
                    raw.execute('SELECT pg_sleep(.05)')
                else:
                    # Exercise the server's actual timeout across the old 5s
                    # failure boundary without needing a slow physical disk.
                    raw.execute('SELECT pg_sleep(5.1)')
            return raw.execute(sql, *args)

    wrapped = SlowCheckpoint()
    c['admin'] = wrapped
    try:
        if cancel_checkpoint:
            with pytest.raises(psycopg.errors.QueryCanceled):
                fence(c)
        else:
            proof = fence(c)
            assert proof['networkFenceVerified'] is True
        assert wrapped.calls == 1
        assert raw.execute('SHOW statement_timeout').fetchone()[0] == '5s'
        assert raw.execute('SELECT pg_is_in_recovery()').fetchone()[0] is False
        assert c['rejected']()
    finally:
        c['admin'] = raw


def test_prepared_transaction_refuses_drain(clusters):
    c = clusters
    writer = c['application']()
    writer.execute('BEGIN')
    writer.execute('INSERT INTO acceptance VALUES (3)')
    writer.execute("PREPARE TRANSACTION 'fence-test'")
    try:
        with pytest.raises(SourceFenceError, match='Prepared transactions'):
            fence(c)
        assert writer.execute('SELECT 1').fetchone() == (1,)
        assert c['application']().execute('SELECT 1').fetchone() == (1,)
    finally:
        c['admin'].execute("ROLLBACK PREPARED 'fence-test'")


def test_wrong_assigned_source_does_not_reload_or_drain(clusters):
    c = clusters
    writer = c['application']()
    with pytest.raises(SourceFenceError, match='source identity'):
        fence(c, system_identifier='1')
    assert writer.execute('SELECT 1').fetchone() == (1,)
    assert c['application']().execute('SELECT 1').fetchone() == (1,)


def test_fenced_source_final_wal_and_lost_promotion_reply_remain_safe_on_restart(clusters):
    import psycopg
    from agent.src.tasks.data_runtime import DataRuntime

    c = clusters
    writer = c['application']()
    writer.execute('INSERT INTO acceptance VALUES (1)')
    writer.execute('BEGIN')
    writer.execute('INSERT INTO acceptance VALUES (2)')
    # Keep target application traffic closed before and after promotion. Its
    # retained administrator connection is separate from application clients.
    with psycopg.connect(host=str(c['root']), port=c['replica_port'], user='postgres',
                        dbname='postgres', autocommit=True, connect_timeout=2) as target:
        target_hba = c['standby'] / 'pg_hba.conf'
        target_fenced = network_fence_content(target_hba.read_bytes(), plan_hash='a' * 64)
        target_hba.write_bytes(target_fenced)
        assert target.execute('SELECT pg_reload_conf()').fetchone()[0]
        source_bound = fence(c)
        source_root = c['primary'].parent
        (source_root / 'fence').write_text('41000003')
        (source_root / 'fence').chmod(0o600)
        with source_runtime_fence(source_root, plan_hash='a' * 64, cluster_generation=41,
                                  expected_fence=41000003) as floor:
            assert floor == 42000000
            c['run']('pg_ctl', '-D', c['primary'], '-m', 'fast', '-w', '-t', '15', 'stop')
            control = c['run']('pg_controldata', '-D', c['primary'])
            assert re.search(r'^Database cluster state:\s+shut down$', control, re.M)
            final = re.search(r'^Latest checkpoint location:\s+([0-9A-F]+/[0-9A-F]+)$', control, re.M)[1]
        assert not (c['primary'] / 'postmaster.pid').exists()
        assert target.execute('SELECT %s::pg_lsn >= %s::pg_lsn',
                              (final, source_bound['writerFenceFlushLsn'])).fetchone()[0]
        end = time.monotonic() + 10
        while not target.execute('SELECT pg_last_wal_replay_lsn()>=%s::pg_lsn', (final,)).fetchone()[0]:
            assert time.monotonic() < end
            time.sleep(.05)

        barrier = PromotionBarrier(c['root'] / 'promotion.json', plan_hash='a' * 64,
                                   system_identifier=c['system_identifier'], source_timeline=c['source_timeline'])
        calls = []

        def lost_reply():
            calls.append('promote')
            assert target.execute('SELECT pg_promote(true,10)').fetchone()[0]
            raise TimeoutError('Simulated lost reply after actual promotion')

        with pytest.raises(TimeoutError):
            barrier.request(lost_reply)
        reopened = PromotionBarrier(c['root'] / 'promotion.json', plan_hash='a' * 64,
                                    system_identifier=c['system_identifier'], source_timeline=c['source_timeline'])
        with pytest.raises(PromotionError):
            reopened.request(lambda: calls.append('duplicate-promote'))
        with pytest.raises(PromotionError):
            reopened.restore_source(lambda: calls.append('restore-old-writer'))
        target.execute('CHECKPOINT')
        identity = target.execute('SELECT system_identifier::text,pg_is_in_recovery(),timeline_id '
                                  'FROM pg_control_system(),pg_control_checkpoint()').fetchone()
        reopened.confirm(system_identifier=identity[0], in_recovery=identity[1], timeline=identity[2])
        assert identity == (c['system_identifier'], False, 2)
        assert calls == ['promote']
        assert target.execute('SELECT * FROM acceptance').fetchall() == [(1,)]
        target.execute('INSERT INTO acceptance VALUES (3)')

    # The real native lock/fence rejects a delayed old-generation start task.
    native = object.__new__(DataRuntime)
    native.root = c['root'] / 'data-runtime'
    with pytest.raises(ValueError, match='Stale operation fence'):
        with native.instance('source', 41099999):
            pytest.fail('A delayed native task reached the stopped source')
    c['run']('pg_ctl', '-D', c['standby'], '-m', 'fast', '-w', '-t', '15', 'stop')
    c['run']('pg_ctl', '-D', c['standby'], '-l', c['root'] / 'standby.log',
             '-o', f"-p {c['replica_port']}", '-w', '-t', '15', 'start')
    with psycopg.connect(host=str(c['root']), port=c['replica_port'], user='postgres',
                        dbname='postgres', autocommit=True, connect_timeout=2) as restarted:
        assert restarted.execute('SELECT pg_is_in_recovery()').fetchone() == (False,)
        assert restarted.execute('SELECT * FROM acceptance ORDER BY id').fetchall() == [(1,), (3,)]
    assert target_hba.read_bytes() == target_fenced
    with pytest.raises(psycopg.OperationalError, match='pg_hba.conf rejects connection'):
        psycopg.connect(host='127.0.0.1', port=c['replica_port'], user='platform', dbname='postgres', connect_timeout=2)
    assert not (c['primary'] / 'postmaster.pid').exists()


def test_retained_pg17_directory_is_adopted_and_runs_the_actual_managed_start_guard(clusters):
    import psycopg

    c = clusters
    if not c['run']('postgres', '--version').startswith('postgres (PostgreSQL) 17.'):
        pytest.skip('Managed retained-volume startup explicitly requires PG17')
    journal = CutoverJournal(c['root'] / 'host-cutover.json', plan_hash='a' * 64,
                            system_identifier=c['system_identifier'], source_timeline=1)
    writer = c['application']()
    writer.execute('INSERT INTO acceptance VALUES (1)')

    def drained():
        end = time.monotonic() + 2
        while c['admin'].execute("SELECT count(*) FROM pg_stat_activity WHERE usename='platform'").fetchone()[0]:
            assert time.monotonic() < end
            time.sleep(.02)
        return {'verified': True}

    journal.advance('writers-quiesced', lambda key: writer.close(), drained)
    values = {}
    journal.advance('source-fenced', lambda key: values.update(bound=fence(c)),
                    lambda: {'verified': c['rejected']()})
    bound = values['bound']
    source_root = c['primary'].parent
    (source_root / 'fence').write_text('41000003')
    (source_root / 'fence').chmod(0o600)

    def stop_source(key):
        with source_runtime_fence(source_root, plan_hash='a' * 64, cluster_generation=41, expected_fence=41000003):
            c['run']('pg_ctl', '-D', c['primary'], '-m', 'fast', '-w', '-t', '15', 'stop')

    journal.advance('source-stopped', stop_source,
                    lambda: {'verified': not (c['primary'] / 'postmaster.pid').exists()
                             and (source_root / 'fence').read_text() == '42000000'})
    final = re.search(r'^Latest checkpoint location:\s+([0-9A-F]+/[0-9A-F]+)$',
                      c['run']('pg_controldata', '-D', c['primary']), re.M)[1]
    with psycopg.connect(host=str(c['root']), port=c['replica_port'], user='postgres',
                        dbname='postgres', autocommit=True, connect_timeout=2) as target:
        def fence_target(key):
            hba = c['standby'] / 'pg_hba.conf'
            hba.write_bytes(network_fence_content(hba.read_bytes(), plan_hash='a' * 64))
            assert target.execute('SELECT pg_reload_conf()').fetchone()[0]

        def replayed():
            end = time.monotonic() + 10
            while not target.execute('SELECT pg_last_wal_replay_lsn()>=%s::pg_lsn', (final,)).fetchone()[0]:
                assert time.monotonic() < end
                time.sleep(.05)
            return {'verified': target.execute('SELECT %s::pg_lsn>=%s::pg_lsn',
                                                (final, bound['writerFenceFlushLsn'])).fetchone()[0]}

        journal.advance('wal-replayed', fence_target, replayed)

        def promote(key):
            assert target.execute('SELECT pg_promote(true,10)').fetchone()[0]
            target.execute('CHECKPOINT')

        def promoted():
            ident, recovery, timeline = target.execute('SELECT system_identifier::text,pg_is_in_recovery(),timeline_id '
                                                       'FROM pg_control_system(),pg_control_checkpoint()').fetchone()
            return dict(verified=ident == c['system_identifier'] and recovery is False and timeline == 2,
                        systemIdentifier=ident, inRecovery=recovery, timeline=timeline)

        journal.advance('target-promoted', promote, promoted)
    former = c['standby'].parent

    def control(data):
        output = c['run']('pg_controldata', '-D', data)
        return dict(systemIdentifier=re.search(r'^Database system identifier:\s+(\d+)$', output, re.M)[1],
                    timeline=int(re.search(r"^Latest checkpoint's TimeLineID:\s+(\d+)$", output, re.M)[1]),
                    state=re.search(r'^Database cluster state:\s+(.+)$', output, re.M)[1])

    managed = former.parent / 'managed'

    def transfer(key):
        (former / 'fence').write_text('1794765527000001')
        (former / 'fence').chmod(0o600)
        with retired_standby_fence(former, plan_hash='a' * 64, expected_fence=1794765527000001):
            c['run']('pg_ctl', '-D', c['standby'], '-m', 'fast', '-w', '-t', '15', 'stop')
        control_hash = sha256((c['standby'] / 'global/pg_control').read_bytes()).hexdigest()
        info = c['standby'].stat()
        values['info'] = info
        values['result'] = adopt_retained_volume(former, managed, plan_hash='a' * 64,
            system_identifier=c['system_identifier'], promoted_timeline=2, control_hash=control_hash,
            device=info.st_dev, inode=info.st_ino, data_uid=info.st_uid, verify_control=control)

    journal.advance('volume-adopted', transfer,
                    lambda: {'verified': control(managed / 'data') == dict(
                        systemIdentifier=c['system_identifier'], timeline=2, state='shut down')})
    result, info = values['result'], values['info']
    assert result['adopted'] and (managed / 'data').stat().st_ino == info.st_ino
    assert not (c['standby'] / 'PG_VERSION').exists()
    # This is the old standby.sh's emptiness precondition before pg_basebackup.
    seed = subprocess.run(['/bin/sh', '-eu', '-c', 'test -z "$(ls -A "$1")"', 'qa', str(c['standby'])],
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=2)
    assert seed.returncode != 0
    # The immutable-image field is rendered but no Docker image is executed in
    # this native test. The actual generated shell guard runs with PG17.12.
    files = {'compose.json': json.dumps({'services': {'postgres': {
        'image': 'sha256:' + '4' * 64, 'command': ['postgres', '-c', 'port=5432'],
        'ports': ['10.77.0.4:28000:5432'], 'cpus': 1, 'mem_limit': 1024**3,
        'volumes': ['@ROOT@/data:/var/lib/postgresql/data', '@ROOT@/snapshots:/snapshots',
                    '@ROOT@/postgres.pass:/config/postgres.pass:ro', '@ROOT@/pgpass:/config/pgpass:ro']}}}),
        'postgres.pass': 'qa-only', 'pgpass': '*:*:*:postgres:qa-only\n'}
    payload = maintenance_primary_payload(files=files, system_identifier=c['system_identifier'],
                                          source_timeline=1, promoted_timeline=2)
    bundle = payload['files']
    socket_dir = managed / payload['directories'][0]
    socket_dir.mkdir(mode=0o700)
    guard = c['root'] / 'promoted-primary.sh'
    guard.write_text(bundle['promoted-primary.sh'])
    launcher = c['root'] / 'managed-postgres.sh'
    launcher.write_text('#!/bin/sh\nset -eu\nexport PATH=' + shlex.quote(str(c['binary'])) + ':"$PATH"\n'
                        'export PGDATA=' + shlex.quote(str(managed / 'data')) + '\n'
                        'exec /bin/sh ' + shlex.quote(str(guard)) + ' ' + shlex.quote(str(c['binary'] / 'postgres')) + ' "$@"\n')
    launcher.chmod(0o700)
    c['started'].append(managed / 'data')
    native_options = (f"-p {c['replica_port']} -c unix_socket_directories={socket_dir} "
                      '-c unix_socket_permissions=0700')
    def managed_live():
        with psycopg.connect(host=str(socket_dir), port=c['replica_port'], user='postgres', dbname='postgres',
                            autocommit=True, connect_timeout=2) as live:
            row = live.execute('SELECT system_identifier::text,pg_is_in_recovery() FROM pg_control_system()').fetchone()
            return {'verified': row == (c['system_identifier'], False)}

    journal.advance('managed-primary-running',
                    lambda key: c['run']('pg_ctl', '-D', managed / 'data', '-p', launcher,
                                        '-l', c['root'] / 'managed.log', '-o', native_options,
                                        '-w', '-t', '15', 'start'), managed_live)
    assert [item['step'] for item in journal.state()['completed']] == list(STEPS[:7])
    with psycopg.connect(host=str(socket_dir), port=c['replica_port'], user='postgres', dbname='postgres',
                        autocommit=True, connect_timeout=2) as live:
        assert live.execute('SELECT pg_is_in_recovery()').fetchone() == (False,)
        assert live.execute('SELECT inet_server_addr() IS NULL').fetchone() == (True,)
        assert live.execute('SHOW unix_socket_permissions').fetchone() == ('0700',)
        assert live.execute('SELECT * FROM acceptance').fetchall() == [(1,)]
        live.execute('INSERT INTO acceptance VALUES (3)')
    c['run']('pg_ctl', '-D', managed / 'data', '-p', launcher, '-l', c['root'] / 'managed.log',
             '-m', 'fast', '-w', '-t', '15', 'restart')
    with psycopg.connect(host=str(socket_dir), port=c['replica_port'], user='postgres', dbname='postgres',
                        autocommit=True, connect_timeout=2) as live:
        assert live.execute('SELECT * FROM acceptance ORDER BY id').fetchall() == [(1,), (3,)]
    assert (managed / 'data').stat().st_ino == info.st_ino
    # Execute the exact remote relay program locally through an SSH-channel
    # adapter. This verifies PG wire traffic and cleanup, not real SSH login.
    class ExecChannel:
        def __init__(self):
            self.process = None

        def settimeout(self, seconds):
            assert seconds == 10

        def exec_command(self, command):
            args = shlex.split(command)
            assert args[:3] == ['python3', '-u', '-c']
            assert args[4] == '/var/lib/platform-agent/data-runtime/instances/managed/volume-pg-maintenance'
            args[0], args[4] = sys.executable, str(socket_dir)
            self.process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL)

        def fileno(self):
            return self.process.stdout.fileno()

        def recv(self, size):
            return os.read(self.process.stdout.fileno(), size)

        def sendall(self, block):
            self.process.stdin.write(block)
            self.process.stdin.flush()

        def shutdown_write(self):
            if self.process is not None and not self.process.stdin.closed:
                self.process.stdin.close()

        def close(self):
            if self.process is None:
                return
            self.shutdown_write()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=2)
            self.process.stdout.close()

    class Transport:
        def __init__(self):
            self.channels = []

        def open_session(self, timeout):
            channel = ExecChannel()
            self.channels.append(channel)
            return channel

    transport = Transport()
    from types import SimpleNamespace
    remote = SimpleNamespace(client=SimpleNamespace(get_transport=lambda: transport))
    with forward_admin_socket(remote, instance_id='managed', remote_port=c['replica_port'],
                              data_uid=os.getuid()) as local:
        assert os.stat(local).st_mode & 0o777 == 0o700
        assert os.stat(Path(local) / '.s.PGSQL.5432').st_mode & 0o777 == 0o600
        for _ in range(2):
            with psycopg.connect(host=local, port=5432, user='postgres', dbname='postgres',
                                autocommit=True, connect_timeout=3) as live:
                assert live.execute('SELECT inet_server_addr() IS NULL').fetchone() == (True,)
                assert live.execute('SELECT * FROM acceptance ORDER BY id').fetchall() == [(1,), (3,)]
    assert not Path(local).exists()
    assert len(transport.channels) == 2
    assert all(c.process.poll() is not None for c in transport.channels)
    with pytest.raises(psycopg.OperationalError, match='pg_hba.conf rejects connection'):
        psycopg.connect(host='127.0.0.1', port=c['replica_port'], user='platform', dbname='postgres', connect_timeout=2)
