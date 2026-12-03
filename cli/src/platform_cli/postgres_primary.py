"""Guard a managed PG17 bundle against booting the wrong or unpromoted volume.

This never initializes or promotes a database. The switchover coordinator must
first fence the old primary, quiesce writers and verify final WAL replay. Its
managed placement and client endpoint updates remain separate required work.
"""

from copy import deepcopy
import json
import re
from ipaddress import IPv4Address, IPv4Network

from .client import ClientError


def promoted_primary_bundle(*, files, system_identifier, source_timeline, promoted_timeline):
    if (
        not isinstance(system_identifier, str)
        or not re.fullmatch(r"[1-9][0-9]{0,19}", system_identifier)
        or int(system_identifier) >= 2**64
        or type(source_timeline) is not int or type(promoted_timeline) is not int
        or not 0 < source_timeline < promoted_timeline < 2**32
    ):
        raise ClientError("Invalid promoted PostgreSQL identity or timeline")
    try:
        result=deepcopy(files)
        compose=json.loads(result['compose.json'])
        if set(compose['services'])!={'postgres'}:raise ValueError()
        service=compose['services']['postgres']
        if not re.fullmatch(r'(?:sha256:|postgres:17[a-zA-Z0-9_.-]*@sha256:)[0-9a-f]{64}',service['image']):raise ValueError()
        if service.get('entrypoint') or service['command'][0]!='postgres':raise ValueError()
        if not all(isinstance(arg,str) for arg in service['command']):raise ValueError()
        required=['@ROOT@/data:/var/lib/postgresql/data','@ROOT@/snapshots:/snapshots',
                  '@ROOT@/postgres.pass:/config/postgres.pass:ro','@ROOT@/pgpass:/config/pgpass:ro']
        if not all(v in service['volumes'] for v in required):raise ValueError()
        if not all(isinstance(result.get(k),str) and result[k] for k in ('pgpass','postgres.pass')):raise ValueError()
        if not service['ports']:raise ValueError()
        for binding in service['ports']:
            address,port,container=binding.split(':')
            target=IPv4Address(address)
            if (not any(target in IPv4Network(cidr) for cidr in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16'))
                    or not 1024<=int(port)<=65535 or container!='5432'):raise ValueError()
        if 'promoted-primary.sh' in result:raise ValueError()
        if service.get('user') not in (None,'999:999'):raise ValueError()
        if service.get('environment',{}).get('PGDATA','/var/lib/postgresql/data')!='/var/lib/postgresql/data':raise ValueError()
    except (ValueError,TypeError,KeyError,IndexError,AttributeError):
        raise ClientError("Expected an immutable-image managed single PostgreSQL bundle") from None
    # Only validated decimal integers are interpolated. Existing postgres args,
    # labels, limits, logging, snapshot mounts and credential files are retained.
    result['promoted-primary.sh']=f'''#!/bin/sh
set -eu
fail() {{ printf '%s\\n' "$1" >&2; exit 78; }}
export LC_ALL=C
: "${{PGDATA:?Existing PGDATA is required}}"
test -s "$PGDATA/PG_VERSION" || fail retained-volume-missing
test "$(cat "$PGDATA/PG_VERSION")" = 17 || fail retained-volume-major-mismatch
postgres --version | grep -Eq '^postgres \\(PostgreSQL\\) 17\\.' || fail postgres-binary-major-mismatch
test ! -e "$PGDATA/standby.signal" || fail standby-not-promoted
test ! -e "$PGDATA/recovery.signal" || fail archive-recovery-present
control=$(pg_controldata "$PGDATA")
system=$(printf '%s\\n' "$control" | sed -n 's/^Database system identifier: *//p')
timeline=$(printf '%s\\n' "$control" | sed -n "s/^Latest checkpoint's TimeLineID: *//p")
test "$system" = {system_identifier} || fail retained-volume-identity-mismatch
test "$timeline" = {promoted_timeline} || fail promoted-timeline-mismatch
exec "$@"
'''
    service['user']='999:999'
    service['entrypoint']=['/bin/sh','/config/promoted-primary.sh']
    service.setdefault('environment',{})['PGDATA']='/var/lib/postgresql/data'
    service['volumes'].append('@ROOT@/promoted-primary.sh:/config/promoted-primary.sh:ro')
    service['healthcheck']={**service.get('healthcheck',{}),
        'test':['CMD-SHELL','[ "$(psql -U postgres -d postgres -Atqc "SELECT NOT pg_is_in_recovery()")" = t ]']}
    result['compose.json']=json.dumps(compose)
    return result


def maintenance_primary_payload(**kwargs):
    """Guarded retained PG17 plus a private, host-mounted admin Unix socket.

    The normal native runtime creates volume-pg-maintenance as 999:999/0700.
    A coordinator's one-off admin container can mount only that directory and
    run as UID 999 without networking. Existing local PG authentication remains
    unchanged; no TCP exception or new trust rule is installed here.
    """
    files = promoted_primary_bundle(**kwargs)
    compose = json.loads(files['compose.json'])
    service = compose['services']['postgres']
    try:
        for mount in service['volumes']:
            target = mount.split(':')[1] if isinstance(mount, str) else mount['target']
            if target == '/var/run/postgresql':
                raise ValueError()
    except (ValueError, KeyError, TypeError, IndexError):
        raise ClientError('Existing Unix socket mounts require explicit reconciliation') from None
    service['volumes'].append('@ROOT@/volume-pg-maintenance:/var/run/postgresql')
    service['command'] += ['-c', 'unix_socket_directories=/var/run/postgresql',
                           '-c', 'unix_socket_permissions=0700']
    files['compose.json'] = json.dumps(compose)
    return {'files': files, 'directories': ['volume-pg-maintenance']}
