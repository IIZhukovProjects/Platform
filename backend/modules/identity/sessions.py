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
    def __init__(self, repository, settings):
        self.repository, self.settings = repository, settings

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

    def authenticate(self, token):
        session = self.repository.one("sessions", token_hash=token_hash(token))
        now = time.time()
        if (
            not session
            or session["revoked"]
            or session["expires_at"] <= now
            or now - session["last_seen_at"] > self.settings.session_idle_seconds
        ):
            raise DomainError("unauthenticated", "Session is invalid or expired")
        user = self.repository.one("users", id=session["user_id"])
        if not user or user["status"] != "active":
            raise DomainError("unauthenticated", "Session is invalid or expired")
        if now - session["last_seen_at"] > 60:
            with self.repository.transaction() as records:
                records.change("sessions", session["id"], last_seen_at=now)
                records.change("users", user["id"], last_seen_at=now)
        return principal_for(self.repository, user, session)

    def view(self, token):
        principal = self.authenticate(token)
        session = found(self.repository, "sessions", principal.session_id)
        user = found(self.repository, "users", principal.user_id)
        platform_permissions = sorted(p for p in PERMISSIONS if principal.allows(p))
        memberships = self.repository.all(
            "memberships", user_id=user["id"], status="active"
        )
        return dict(
            memberships=[public_membership(m) for m in memberships],
            roles=[
                public_role(self.repository.one("roles", id=role_id))
                for role_id in sorted({m["role_id"] for m in memberships})
            ],
            user=public_user(self.repository, user),
            session=dict(
                id=session["id"],
                userId=user["id"],
                expiresAt=stamp(session["expires_at"]),
                lastAuthenticatedAt=stamp(session["created_at"]),
                membershipIds=[
                    m["id"]
                    for m in self.repository.all(
                        "memberships", user_id=user["id"], status="active"
                    )
                ],
                permissions=["*"] if principal.admin else platform_permissions,
                csrfToken=session["csrf"],
                authenticationMethods=["password"],
                stepUp={"verifiedUntil": None},
                locale="ru",
                timezone="UTC",
            ),
            scopedPermissions=[
                {"scope": scope, "projectId": project, "permissions": list(permissions)}
                for scope, project, permissions in principal.grants
            ],
        )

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
