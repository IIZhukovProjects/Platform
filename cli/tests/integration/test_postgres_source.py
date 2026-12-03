"""Opt-in native PostgreSQL test; owns two disposable loopback-only clusters.

PLATFORM_QA_PG_BIN must explicitly name the bin directory. This never uses a
running local or remote PostgreSQL service, and never modifies a system config.
"""

from hashlib import sha256
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time

import pytest

from platform_cli.postgres_source import SourceFenceError, network_fence_content, quiesce_source


pytestmark = pytest.mark.skipif(not os.environ.get('PLATFORM_QA_PG_BIN'), reason='explicit disposable PostgreSQL opt-in required')


@pytest.fixture
def clusters():
    import psycopg

    binary = Path(os.environ['PLATFORM_QA_PG_BIN'])

    def run(name, *args):
        return subprocess.run([str(binary / name), *map(str, args)], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=30, check=True).stdout

    def free_port():
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            return sock.getsockname()[1]

    with tempfile.TemporaryDirectory(prefix='pg-fence-', dir='/private/tmp') as directory:
        root = Path(directory)
        primary, standby = root / 'primary', root / 'standby'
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
                       system_identifier=identity[0], source_timeline=identity[1])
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
