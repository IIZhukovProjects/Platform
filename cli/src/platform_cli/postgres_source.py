"""Fence ordinary source-DB connections before an authorized primary move.

This does not promote, stop PostgreSQL, change roles or fence native-runtime
tasks. Its caller owns maintenance and durable intent, installs the prepared
HBA file atomically, and keeps a dedicated superuser connection established
before the TCP rejection rules are loaded. The old primary remains fenced on
any error. Source restoration must go through the promotion barrier.
"""

from hashlib import sha256
from ipaddress import ip_address
import re
import time


class SourceFenceError(RuntimeError):
    pass


def network_fence_content(original, *, plan_hash):
    if (not isinstance(original, bytes) or not original or b'\x00' in original
            or b'platform-primary-move:' in original
            or not isinstance(plan_hash, str) or not re.fullmatch(r'[a-f0-9]{64}', plan_hash)):
        raise SourceFenceError('Invalid or already fenced source HBA')
    # "all" databases excludes physical replication. Keep the existing
    # replication and local-administration policy; do not introduce new trust.
    prefix = (f'# platform-primary-move:{plan_hash}\n'
              'host all all 0.0.0.0/0 reject\n'
              'host all all ::/0 reject\n').encode('ascii')
    return prefix + original


def quiesce_source(connection, *, system_identifier, source_timeline,
                   fenced_hba_hash, replication_peer_address, standby_application,
                   probe_rejected, timeout=15):
    """Reload an installed HBA fence, drain clients, return a writer WAL bound.

    probe_rejected must attempt a NEW TCP application login to this assigned
    source and return True only for PostgreSQL's explicit HBA rejection. A
    timeout, refusal, password error or DNS failure is not proof of fencing.
    replication_peer_address is what this primary observes; a compatibility
    proxy can make it differ from the independently authenticated standby IP.
    The returned WAL bound precedes clean shutdown; the coordinator must also
    verify/replay the final shutdown checkpoint before target promotion.
    """
    if (not isinstance(system_identifier, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', system_identifier)
            or int(system_identifier) >= 2**64 or type(source_timeline) is not int
            or not 0 < source_timeline < 2**32
            or not isinstance(fenced_hba_hash, str) or not re.fullmatch(r'[a-f0-9]{64}', fenced_hba_hash)
            or not isinstance(standby_application, str) or not standby_application
            or type(timeout) not in (int, float) or not 0 < timeout <= 60
            or not callable(probe_rejected)):
        raise SourceFenceError('Invalid source-fence scope')
    try:
        replication_peer_address = str(ip_address(replication_peer_address))
    except ValueError:
        raise SourceFenceError('Invalid standby address') from None
    if connection.autocommit is not True:
        raise SourceFenceError('A dedicated autocommit administrator connection is required')

    def one(sql, args=None):
        return connection.execute(sql, args).fetchone()

    def identity():
        row = one("SELECT pg_is_in_recovery(),system_identifier::text,timeline_id,"
                  "session_user,current_user,(SELECT rolsuper FROM pg_roles WHERE rolname=session_user) "
                  "FROM pg_control_system(),pg_control_checkpoint()")
        if (row[:3] != (False, system_identifier, source_timeline)
                or row[3:5] != ('postgres', 'postgres') or row[5] is not True):
            raise SourceFenceError('Assigned source identity or administrator differs')

    def prerequisites():
        if one('SELECT count(*) FROM pg_prepared_xacts')[0]:
            raise SourceFenceError('Prepared transactions must be resolved before writer fencing')
        if one('SELECT count(*) FROM pg_subscription')[0]:
            raise SourceFenceError('Logical subscription writers require explicit reconciliation')
        rows = connection.execute('SELECT host(client_addr),application_name,state FROM pg_stat_replication').fetchall()
        if rows != [(replication_peer_address, standby_application, 'streaming')]:
            raise SourceFenceError('Expected exactly the assigned streaming physical standby')

    def verify_file():
        raw = bytes(one("SELECT pg_read_binary_file(current_setting('hba_file'))")[0])
        if sha256(raw).hexdigest() != fenced_hba_hash:
            raise SourceFenceError('Installed source HBA differs from the durable plan')
        if one('SELECT count(*) FROM pg_hba_file_rules WHERE error IS NOT NULL')[0]:
            raise SourceFenceError('Source HBA has parse errors')
        rows = connection.execute("SELECT type,database,user_name,address,netmask,auth_method "
            "FROM pg_hba_file_rules r WHERE line_number IN (2,3) AND "
            "coalesce(to_jsonb(r)->>'file_name',current_setting('hba_file'))=current_setting('hba_file') "
            "ORDER BY line_number").fetchall()
        if rows != [('host', ['all'], ['all'], '0.0.0.0', '0.0.0.0', 'reject'),
                    ('host', ['all'], ['all'], '::', '::', 'reject')]:
            raise SourceFenceError('The source HBA must begin with both network rejection rules')

    # This connection is dedicated to maintenance, never borrowed from an app
    # pool. Bound individual SQL calls as well as the surrounding observation.
    connection.execute("SET statement_timeout='5s'")
    connection.execute("SET lock_timeout='1s'")
    identity()
    prerequisites()
    verify_file()
    loaded_before = one('SELECT pg_conf_load_time()')[0]
    if one('SELECT pg_reload_conf()')[0] is not True:
        raise SourceFenceError('Source configuration reload was not requested')
    deadline = time.monotonic() + timeout
    while True:
        # A reload request is asynchronous. Require both a newly loaded config
        # and a fresh network rejection while this admin connection stays alive.
        if one('SELECT pg_conf_load_time()')[0] > loaded_before and probe_rejected() is True:
            break
        if time.monotonic() >= deadline:
            raise SourceFenceError('A loaded network fence was not proved')
        time.sleep(.05)
    verify_file()
    while True:
        # Never kill the retained control connection or the physical walsender.
        connection.execute("SELECT pg_terminate_backend(pid,1000) FROM pg_stat_activity "
                           "WHERE backend_type='client backend' AND pid<>pg_backend_pid()").fetchall()
        if one("SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend' "
               "AND pid<>pg_backend_pid()")[0] == 0:
            break
        if time.monotonic() >= deadline:
            raise SourceFenceError('Source client sessions did not drain')
        time.sleep(.05)
    identity()
    prerequisites()
    verify_file()
    # Checkpoint flushes dirty pages and syncs relation files. On the slow
    # source disk that motivates a move, the ordinary five-second SQL budget
    # can cancel a healthy flush. Keep a separate bounded maintenance budget;
    # restore the short query budget even when PostgreSQL cancels the command.
    connection.execute("SET statement_timeout='120s'")
    try:
        connection.execute('CHECKPOINT')
    finally:
        connection.execute("SET statement_timeout='5s'")
    bound = one('SELECT pg_current_wal_flush_lsn()::text')[0]
    if not isinstance(bound, str) or not re.fullmatch(r'[0-9A-F]+/[0-9A-F]+', bound):
        raise SourceFenceError('Invalid source WAL bound')
    return {'systemIdentifier': system_identifier, 'sourceTimeline': source_timeline,
            'writerFenceFlushLsn': bound, 'networkFenceVerified': True,
            'nativeRuntimeFenced': False, 'sourceStopped': False}
