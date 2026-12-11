"""Disposable, authenticated identity projections; PostgreSQL owns invalidation.

A cache hit never authenticates a session. The caller first reads the live
session/user and transactional generation in one DB statement. Old-generation
fills are harmless even if Valkey fails over or restores an older snapshot.
"""

import hashlib
import json
from uuid import uuid4

from cryptography.fernet import InvalidToken
from sqlalchemy import inspect, insert, select, text

from platform_backend.common.cache import CacheUnavailable
from .permissions import PERMISSIONS, READ_MANAGERS
from .repository import security_state


_FORMAT = 1
_FINGERPRINT = hashlib.sha256(json.dumps(
    [_FORMAT, PERMISSIONS, READ_MANAGERS], sort_keys=True,
    separators=(',', ':'),
).encode()).hexdigest()[:24]
_MAX_VALUE_BYTES = 512 * 1024


class IdentitySnapshotCache:
    """Store only memberships/roles, never cookies, CSRF, user or session rows.

    The sealer must authenticate ciphertext with a platform-only key, derived
    separately from other encryption purposes. Both the cache key and payload
    are authenticated to prevent cross-user/environment/generation replay.
    """

    def __init__(self, cache, sealer, *, ttl_seconds=300, namespace='platform'):
        if not 1 <= ttl_seconds <= 3600:
            raise ValueError('Identity snapshot TTL must be between 1 and 3600 seconds')
        self.cache, self.sealer = cache, sealer
        self.ttl_seconds = ttl_seconds
        self.namespace = hashlib.sha256(namespace.encode()).hexdigest()[:24]

    def key(self, user_id, version):
        digest = hashlib.sha256(json.dumps([self.namespace, _FINGERPRINT,
            user_id, list(version)], separators=(',', ':')).encode()).hexdigest()
        return 'platform-cache:identity:v1:' + digest

    def get(self, user_id, version):
        key = self.key(user_id, version)
        try:
            value = self.cache.get(key)
            if not isinstance(value, bytes) or len(value) > _MAX_VALUE_BYTES:
                return None
            data = json.loads(self.sealer.decrypt(value, ttl=self.ttl_seconds))
            if (not isinstance(data, dict) or data.get('key') != key
                    or data.get('version') != list(version)
                    or data.get('userId') != user_id
                    or data.get('format') != _FORMAT):
                return None
            members, roles = data['memberships'], data['roles']
            if not isinstance(members, list) or not isinstance(roles, dict):
                return None
            # Authenticated values still undergo schema checks, so a rolling
            # deployment never turns malformed/older projections into grants.
            for member in members:
                if (not isinstance(member, dict) or member.get('user_id') != user_id
                        or not {'id', 'role_id', 'scope_type', 'project_id',
                                'status', 'created_at', 'revision'} <= member.keys()):
                    return None
            for identity, role in roles.items():
                if (not isinstance(role, dict) or role.get('id') != identity
                        or not {'key', 'name', 'description', 'permissions',
                                'scope_types', 'built_in'} <= role.keys()):
                    return None
                if (not isinstance(json.loads(role['permissions']), list)
                        or not isinstance(json.loads(role['scope_types']), list)):
                    return None
            return members, roles
        except (CacheUnavailable, InvalidToken, ValueError, TypeError, KeyError,
                UnicodeError, RecursionError):
            # Do not log exceptions or cache values: connection URLs and
            # private metadata must not escape through diagnostic output.
            return None

    def put(self, user_id, version, members, roles):
        key = self.key(user_id, version)
        value = json.dumps(dict(format=_FORMAT, key=key, userId=user_id,
            version=list(version), memberships=members, roles=roles),
            separators=(',', ':'), sort_keys=True).encode()
        if len(value) > _MAX_VALUE_BYTES // 2:
            return
        try:
            self.cache.set(key, self.sealer.encrypt(value), self.ttl_seconds)
        except CacheUnavailable:
            pass


def install_security_epoch(connection):
    """Migration 43: same-transaction invalidation, including direct SQL.

    Every security mutation creates a fresh random generation as well as a
    diagnostic counter. After database restore/fork, a later history cannot
    reuse a cache key from the abandoned history at the same integer epoch.
    Activity timestamps are deliberately excluded; every other current/future
    identity column is meaningful. Trigger/table changes need a new migration.
    """
    security_state.create(connection, checkfirst=True)
    if connection.execute(select(security_state.c.id).where(
            security_state.c.id == 1)).first() is None:
        connection.execute(insert(security_state).values(id=1,
            namespace=uuid4().hex, epoch=0, generation=uuid4().hex))
    dialect = connection.dialect.name
    if dialect not in ('postgresql', 'sqlite'):
        raise ValueError('Identity cache requires PostgreSQL or SQLite triggers')
    schema = connection.get_execution_options().get('schema_translate_map', {}).get(None)
    if dialect == 'postgresql' and schema is None:
        schema = connection.scalar(text('SELECT current_schema()'))
    quote = connection.dialect.identifier_preparer.quote
    prefix = quote(schema) + '.' if schema else ''
    state_name = prefix + quote(security_state.name)
    inspector = inspect(connection)
    tables = ('identity_users', 'identity_roles', 'identity_memberships',
              'identity_sessions', 'identity_invitations', 'control_settings')
    if dialect == 'postgresql':
        function = prefix + quote('identity_advance_security_epoch')
        connection.exec_driver_sql(f'''CREATE OR REPLACE FUNCTION {function}()
            RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
            UPDATE {state_name} SET epoch = epoch + 1,
                generation = pg_catalog.gen_random_uuid()::text WHERE id = 1;
            IF NOT FOUND THEN RAISE EXCEPTION 'Missing identity security generation'; END IF;
            RETURN NULL; END $$''')
    for table in tables:
        if not inspector.has_table(table, schema=schema):
            continue
        qualified = prefix + quote(table)
        columns = [c['name'] for c in inspector.get_columns(table, schema=schema)
                   if not (table in ('identity_users', 'identity_sessions')
                           and c['name'] == 'last_seen_at')]
        if dialect == 'postgresql':
            changed = ' OR '.join(f'OLD.{quote(c)} IS DISTINCT FROM NEW.{quote(c)}'
                                  for c in columns)
            for event, when, level in (
                    ('INSERT OR DELETE OR TRUNCATE', '', 'STATEMENT'),
                    ('UPDATE', f'WHEN ({changed})', 'ROW')):
                name = quote(table + '_security_' + level.lower())
                connection.exec_driver_sql(f'DROP TRIGGER IF EXISTS {name} ON {qualified}')
                connection.exec_driver_sql(f'CREATE TRIGGER {name} AFTER {event} ON {qualified} '
                    f'FOR EACH {level} {when} EXECUTE FUNCTION {function}()')
        else:
            changed = ' OR '.join(f'OLD.{quote(c)} IS NOT NEW.{quote(c)}' for c in columns)
            for event in ('INSERT', 'UPDATE', 'DELETE'):
                name = quote(table + '_security_' + event.lower())
                when = f'WHEN {changed}' if event == 'UPDATE' else ''
                connection.exec_driver_sql(f'CREATE TRIGGER IF NOT EXISTS {name} '
                    f'AFTER {event} ON {qualified} {when} BEGIN '
                    f'UPDATE {state_name} SET epoch = epoch + 1, '
                    f'generation = lower(hex(randomblob(16))) WHERE id = 1; '
                    f"SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM {state_name} WHERE id=1) "
                    "THEN RAISE(ABORT, 'Missing identity security generation') END; END")
