"""Password authentication, database sessions, revocation and live authorization."""

import secrets
import time
from functools import lru_cache
from platform_backend.common.errors import DomainError
from .passwords import password_hash, verify_password, token_hash
from .access import principal_for, public_user, public_role, public_membership, stamp
from .accounts import found, ident, record_audit
from .permissions import PERMISSIONS


@lru_cache(maxsize=1)
def dummy_hash():
    return password_hash("a-fixed-dummy-password-value")


class Sessions:
    def __init__(self, repository, settings, security_cache=None):
        self.repository, self.settings = repository, settings
        self.security_cache = security_cache

    def login(self, login, password, client_ip):
        now = time.time()
        keys = [
            (token_hash("ip:" + client_ip), 50),
            (token_hash("login:" + client_ip + ":" + login.casefold()), 8),
        ]
        with self.repository.transaction() as records:
            for key, limit in keys:
                item = records.one("attempts", id=key)
                if item and now - item["window_at"] < 900:
                    if item["count"] >= limit:
                        raise DomainError(
                            "rate_limited", "Too many login attempts; retry later"
                        )
                    records.change("attempts", key, count=item["count"] + 1)
                elif item:
                    records.change("attempts", key, count=1, window_at=now)
                else:
                    records.add("attempts", id=key, count=1, window_at=now)
        candidate = self.repository.one(
            "users", login=login.strip().casefold()
        ) or self.repository.one("users", email=login.strip().casefold())
        valid = verify_password(
            password,
            candidate["password_hash"]
            if candidate and candidate["password_hash"]
            else dummy_hash(),
        )
        if not candidate or not valid or candidate["status"] != "active":
            raise DomainError("unauthenticated", "Invalid credentials")
        token, csrf, identity = (
            secrets.token_urlsafe(32),
            secrets.token_urlsafe(32),
            ident("session"),
        )
        with self.repository.transaction() as records:
            current = found(records, "users", candidate["id"])
            if (
                current["status"] != "active"
                or current["password_hash"] != candidate["password_hash"]
            ):
                raise DomainError("unauthenticated", "Invalid credentials")
            records.add(
                "sessions",
                id=identity,
                user_id=current["id"],
                token_hash=token_hash(token),
                csrf=csrf,
                created_at=now,
                expires_at=now + self.settings.session_seconds,
                last_seen_at=now,
                revoked=False,
            )
            records.change("users", current["id"], last_seen_at=now)
            record_audit(records, current["id"], "session.created", identity)
        return token, self.view(token)

    def _read_session(self, token, *, view=False):
        if not token:
            raise DomainError('unauthenticated', 'Session is invalid or expired')
        # Reuse the same role projection for human-session authorization and
        # bootstrap. Every request validates live session/user/generation in DB.
        cache = self.security_cache
        for _ in range(3):
            try:
                return self._read_session_once(token, view=view, cache=cache)
            except _GenerationChanged:
                continue
        # Continuous unrelated identity writes must not make login unusable.
        # A consistent DB snapshot avoids combining grants from opposite sides
        # of a security transaction when unrelated writes keep changing epoch.
        return self._read_session_once(token, view=view, consistent_snapshot=True)

    def _read_session_once(self, token, *, view=False, cache=None, consistent_snapshot=False):
        now = time.time()
        pending_fill = None
        options = {'security_snapshot': True} if cache else {}
        if consistent_snapshot:
            options['consistent_snapshot'] = True
        with self.repository.read(**options) as records:
            found = records.session_user(token_hash(token), include_epoch=True) if cache else records.session_user(token_hash(token))
            session, user = found[:2] if found else (None, None)
            if (not session or session['revoked'] or session['expires_at'] <= now
                    or now-session['last_seen_at'] > self.settings.session_idle_seconds):
                raise DomainError('unauthenticated', 'Session is invalid or expired')
            if not user or user['status'] != 'active':
                raise DomainError('unauthenticated', 'Session is invalid or expired')
            result = None
            if view or cache:
                version = found[2] if cache else None
                snapshot = cache.get(user['id'], version) if cache else None
                if snapshot is None:
                    memberships = records.all('memberships', user_id=user['id'])
                    roles = records.roles_by_id({m['role_id'] for m in memberships})
                    if cache:
                        if records.security_version() != version:
                            raise _GenerationChanged
                        pending_fill = user['id'], version, memberships, roles
                else:
                    memberships, roles = snapshot
                principal = principal_for(records, user, session,
                    memberships=memberships, roles=roles)
            if view:
                active = [m for m in memberships if m['status']=='active']
                result = dict(
                    memberships=[public_membership(m) for m in active],
                    roles=[public_role(roles[ident]) for ident in sorted(
                        {m['role_id'] for m in active}) if ident in roles],
                    user=public_user(records, user, memberships=memberships,
                        roles=roles, principal=principal),
                    session=dict(id=session['id'], userId=user['id'],
                        expiresAt=stamp(session['expires_at']),
                        lastAuthenticatedAt=stamp(session['created_at']),
                        membershipIds=[m['id'] for m in active],
                        permissions=['*'] if principal.admin else sorted(
                            p for p in PERMISSIONS if principal.allows(p)),
                        csrfToken=session['csrf'], authenticationMethods=['password'],
                        stepUp={'verifiedUntil':None}, locale='ru', timezone='UTC'),
                    scopedPermissions=[dict(scope=scope,projectId=project,
                        permissions=list(permissions))
                        for scope,project,permissions in principal.grants])
            elif not cache:
                principal = principal_for(records, user, session)
            # A bounded KV read may cross an absolute/idle deadline. Do not
            # extend session lifetime by serving a cached projection.
            current = time.time()
            if (session['expires_at'] <= current
                    or current-session['last_seen_at'] > self.settings.session_idle_seconds):
                raise DomainError('unauthenticated', 'Session is invalid or expired')
        if pending_fill is not None:
            # Never keep a read checkout while cache adapters perform I/O or
            # while the activity update takes its writer transaction.
            cache.put(*pending_fill)
        # Release the read checkout before taking a writer transaction. Works
        # with a one-connection pool and preserves live revocation/idle expiry.
        if now-session['last_seen_at'] > 60:
            self.repository.touch_session(session, user['id'], now, self.settings.session_idle_seconds)
        return principal, result

    def authenticate(self, token):
        return self._read_session(token)[0]

    def bootstrap(self, token):
        return self._read_session(token, view=True)

    def view(self, token):
        return self.bootstrap(token)[1]

    def list(self, actor):
        return [
            dict(
                id=s["id"],
                createdAt=stamp(s["created_at"]),
                expiresAt=stamp(s["expires_at"]),
                lastSeenAt=stamp(s["last_seen_at"]),
                revoked=s["revoked"],
                current=s["id"] == actor.session_id,
            )
            for s in self.repository.all("sessions", user_id=actor.user_id)
        ]

    def revoke(self, actor, identity):
        with self.repository.transaction() as records:
            session = found(records, "sessions", identity)
            if session["user_id"] != actor.user_id:
                raise DomainError("not_found", "Session not found")
            records.change("sessions", identity, revoked=True)
            record_audit(records, actor.user_id, "session.revoked", identity)

    def password(self, actor, current, replacement):
        try:
            encoded = password_hash(replacement)
        except ValueError as exc:
            raise DomainError("invalid_input", str(exc)) from None
        with self.repository.transaction() as records:
            user = found(records, "users", actor.user_id)
            if not verify_password(current, user["password_hash"]):
                raise DomainError("unauthenticated", "Current password is incorrect")
            records.change(
                "users",
                user["id"],
                password_hash=encoded,
                revision=user["revision"] + 1,
            )
            for session in records.all("sessions", user_id=user["id"]):
                records.change("sessions", session["id"], revoked=True)
            record_audit(records, actor.user_id, "password.changed", user["id"])


def check_session(identity, session_id):
    row = identity.repository.one("sessions", id=session_id)
    now = time.time()
    if (
        not row or row["revoked"] or row["expires_at"] <= now
        or row["last_seen_at"] + identity.sessions.settings.session_idle_seconds <= now
    ):
        raise DomainError("unauthenticated", "Platform session expired")
    user = identity.repository.one("users", id=row["user_id"])
    if not user or user["status"] != "active":
        raise DomainError("unauthenticated", "Platform session expired")
    return principal_for(identity.repository, user, row), user, row["expires_at"]


class _GenerationChanged(Exception):
    """Retry a projection whose security transaction committed during fill."""
