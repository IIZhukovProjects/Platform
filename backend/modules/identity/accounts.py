"""Administrative users, invitation-only onboarding and scoped role assignments."""

import json
import re
import secrets
import time
from uuid import uuid4
from sqlalchemy.exc import IntegrityError
from platform_backend.common.errors import DomainError
from .permissions import PERMISSIONS, validate_role
from .passwords import password_hash, token_hash, verify_password
from .access import principal_for, public_user, public_role, public_membership, stamp
from .integrations import SMTPDelivery, verify_telegram


def ident(prefix):
    return prefix + "_" + uuid4().hex


def normalize_email(email):
    value = email.strip().casefold()
    if len(value) > 254 or not re.fullmatch(
        r"[^\s@\r\n]+@[^\s@\r\n]+\.[^\s@\r\n]+", value
    ):
        raise DomainError("invalid_input", "Invalid email address")
    return value


def normalize_login(login):
    value = login.strip().lower()
    if not re.fullmatch("[a-z0-9][a-z0-9_.-]{2,63}", value):
        raise DomainError(
            "invalid_input",
            "Login must contain 3 to 64 lowercase letters, digits, dots, hyphens or underscores",
        )
    return value


def found(records, kind, identity):
    value = records.one(kind, id=identity)
    if value is None:
        raise DomainError("not_found", "Identity resource not found")
    return value


def record_audit(records, actor, action, target):
    records.add(
        "audit",
        id=ident("iaudit"),
        actor_id=actor,
        action=action,
        target_id=target,
        created_at=time.time(),
    )


def check_admin_remaining(records):
    if not any(
        principal_for(records, u).admin for u in records.all("users", status="active")
    ):
        raise DomainError("conflict", "Cannot remove the last active administrator")


def add_grant(records, user_id, grant, actor):
    role = found(records, "roles", grant["roleId"])
    scope = grant["scope"]
    if scope["type"] not in json.loads(role["scope_types"]) or (
        scope["type"] == "project"
    ) != bool(scope.get("projectId")):
        raise DomainError("invalid_input", "Role or project scope is invalid")
    if role["key"] == "administrator" and not actor.admin:
        raise DomainError(
            "forbidden", "Only an administrator can grant administrator access"
        )
    values = dict(
        user_id=user_id,
        role_id=role["id"],
        scope_type=scope["type"],
        project_id=scope.get("projectId") or "",
    )
    previous = records.one("memberships", **values)
    if previous:
        records.change(
            "memberships",
            previous["id"],
            status="active",
            revision=previous["revision"] + 1,
        )
        return previous["id"]
    membership_id = ident("membership")
    records.add(
        "memberships",
        id=membership_id,
        **values,
        status="active",
        revision=1,
        created_at=time.time(),
    )
    return membership_id


class Accounts:
    def __init__(self, repository, settings, delivery=None):
        self.repository, self.settings = repository, settings
        self.delivery = delivery or SMTPDelivery(settings)

    def seed_roles(self):
        with self.repository.transaction() as records:
            definitions = [("role_administrator", "administrator", ["*"], ["platform"])]
            definitions += [
                ("role_" + action.replace(".", "_"), action, [action], scopes)
                for action, scopes in PERMISSIONS.items()
            ]
            for identity, key, permissions, scopes in definitions:
                if not records.one("roles", id=identity):
                    records.add(
                        "roles",
                        id=identity,
                        key=key,
                        name=key,
                        description="Built-in " + key,
                        permissions=json.dumps(permissions),
                        scope_types=json.dumps(scopes),
                        built_in=True,
                    )

    def users(self, actor):
        actor.require("identity.users.read")
        with self.repository.read() as records:
            users = records.all('users')
            by_user = {u['id']: [] for u in users}
            for membership in records.all('memberships'):
                if membership['user_id'] in by_user:
                    by_user[membership['user_id']].append(membership)
            roles = {r['id']: r for r in records.all('roles')}
            return [public_user(records, user, memberships=by_user[user['id']], roles=roles)
                    for user in users]

    def user(self, actor, identity):
        actor.require("identity.users.read")
        return public_user(self.repository, found(self.repository, "users", identity))

    def create_user(self, actor, email, name):
        actor.require("identity.users.manage")
        email = normalize_email(email)
        try:
            with self.repository.transaction() as records:
                user = records.add(
                    "users",
                    id=ident("user"),
                    name=name,
                    email=email,
                    login=None,
                    password_hash=None,
                    status="invited",
                    is_admin=False,
                    telegram_id=None,
                    telegram_username=None,
                    email_verified=False,
                    created_at=time.time(),
                    last_seen_at=None,
                    revision=1,
                )
                record_audit(records, actor.user_id, "user.created", user["id"])
                return public_user(records, user)
        except IntegrityError:
            raise DomainError("conflict", "Email or login already exists") from None

    def change_user(self, actor, identity, changes):
        actor.require("identity.users.manage")
        if set(changes) - {"name", "status"}:
            raise DomainError("invalid_input", "Unsupported user changes")
        with self.repository.transaction() as records:
            user = found(records, "users", identity)
            if principal_for(records, user).admin and not actor.admin:
                raise DomainError(
                    "forbidden", "Only administrator can change an administrator"
                )
            if changes.get("status") == "active" and not user["password_hash"]:
                raise DomainError("conflict", "User must complete invitation first")
            records.change("users", identity, **changes, revision=user["revision"] + 1)
            if changes.get("status") == "disabled":
                for session in records.all("sessions", user_id=identity):
                    records.change("sessions", session["id"], revoked=True)
                for invitation in records.all("invitations", user_id=identity):
                    records.change("invitations", invitation["id"], revoked=True)
            check_admin_remaining(records)
            record_audit(records, actor.user_id, "user.updated", identity)
            return public_user(records, found(records, "users", identity))

    def roles(self, actor):
        actor.require("identity.roles.read")
        return [public_role(r) for r in self.repository.all("roles")]

    def put_role(
        self, actor, key, name, description, permissions, scope_types, identity=None
    ):
        actor.require("identity.roles.manage")
        validate_role(permissions, scope_types)
        try:
            with self.repository.transaction() as records:
                if identity:
                    if found(records, "roles", identity)["built_in"]:
                        raise DomainError(
                            "conflict", "Built-in roles cannot be changed"
                        )
                    records.change(
                        "roles",
                        identity,
                        key=key,
                        name=name,
                        description=description,
                        permissions=json.dumps(sorted(set(permissions))),
                        scope_types=json.dumps(sorted(set(scope_types))),
                    )
                else:
                    identity = ident("role")
                    records.add(
                        "roles",
                        id=identity,
                        key=key,
                        name=name,
                        description=description,
                        permissions=json.dumps(sorted(set(permissions))),
                        scope_types=json.dumps(sorted(set(scope_types))),
                        built_in=False,
                    )
                record_audit(records, actor.user_id, "role.saved", identity)
                return public_role(records.one("roles", id=identity))
        except IntegrityError:
            raise DomainError("conflict", "Role key already exists") from None

    def delete_role(self, actor, identity):
        actor.require("identity.roles.manage")
        with self.repository.transaction() as records:
            if found(records, "roles", identity)["built_in"]:
                raise DomainError("conflict", "Built-in roles cannot be removed")
            if records.all("memberships", role_id=identity):
                raise DomainError("conflict", "Remove role memberships first")
            records.remove("roles", identity)
            record_audit(records, actor.user_id, "role.deleted", identity)

    def memberships(self, actor, user_id=None):
        actor.require("identity.users.read")
        return [
            public_membership(m)
            for m in self.repository.all(
                "memberships", **({"user_id": user_id} if user_id else {})
            )
        ]

    def grant(self, actor, user_id, grant, identity=None):
        actor.require("identity.memberships.manage")
        with self.repository.transaction() as records:
            found(records, "users", user_id)
            if identity:
                old = found(records, "memberships", identity)
                if old["user_id"] != user_id:
                    raise DomainError(
                        "invalid_input", "Membership belongs to another user"
                    )
                records.remove("memberships", identity)
            membership_id = add_grant(records, user_id, grant, actor)
            check_admin_remaining(records)
            record_audit(records, actor.user_id, "membership.granted", membership_id)
            return public_membership(found(records, "memberships", membership_id))

    def revoke_grant(self, actor, identity):
        actor.require("identity.memberships.manage")
        with self.repository.transaction() as records:
            found(records, "memberships", identity)
            records.remove("memberships", identity)
            check_admin_remaining(records)
            record_audit(records, actor.user_id, "membership.revoked", identity)

    def invite(
        self,
        actor,
        email=None,
        user_id=None,
        grants=(),
        delivery="link",
        purpose="enroll",
    ):
        actor.require("identity.invitations.manage")
        if grants:
            actor.require("identity.memberships.manage")
        if purpose == "reset":
            actor.require("identity.users.manage")
        if delivery not in ("link", "email") or purpose not in ("enroll", "reset"):
            raise DomainError(
                "invalid_input", "Unsupported invitation purpose or delivery"
            )
        email = normalize_email(email) if email else None
        if delivery == "email" and (
            not email or not self.settings.smtp_host or not self.settings.smtp_sender
        ):
            raise DomainError(
                "unavailable",
                "Email invitation requires recipient and SMTP configuration",
            )
        token, now = secrets.token_urlsafe(32), time.time()
        with self.repository.transaction() as records:
            user = (
                found(records, "users", user_id)
                if user_id
                else (records.one("users", email=email) if email else None)
            )
            if user:
                if principal_for(records, user).admin and not actor.admin:
                    raise DomainError(
                        "forbidden",
                        "Only administrator can reset administrator credentials",
                    )
                if email and user["email"] and email != user["email"]:
                    raise DomainError("invalid_input", "Email does not match user")
                if user["status"] == "disabled" or (
                    purpose == "enroll" and user["status"] != "invited"
                ):
                    raise DomainError("conflict", "Account cannot use this invitation")
                email, user_id = user["email"], user["id"]
                for old in records.all("invitations", user_id=user_id):
                    records.change("invitations", old["id"], revoked=True)
            elif purpose != "enroll":
                raise DomainError(
                    "invalid_input", "Password reset requires an existing user"
                )
            if email:
                for old in records.all("invitations", email=email):
                    records.change("invitations", old["id"], revoked=True)
            for grant in grants:
                role = found(records, "roles", grant["roleId"])
                if grant["scope"]["type"] not in json.loads(role["scope_types"]) or (
                    grant["scope"]["type"] == "project"
                ) != bool(grant["scope"].get("projectId")):
                    raise DomainError("invalid_input", "Invalid invitation grant")
                if role["key"] == "administrator" and not actor.admin:
                    raise DomainError(
                        "forbidden", "Only administrator may invite an administrator"
                    )
            invitation_id = ident("invitation")
            records.add(
                "invitations",
                id=invitation_id,
                user_id=user_id,
                token_hash=token_hash(token),
                email=email,
                delivery=delivery,
                purpose=purpose,
                grants=json.dumps(list(grants)),
                created_by=actor.user_id,
                created_at=now,
                expires_at=now + self.settings.invitation_seconds,
                consumed_at=None,
                revoked=False,
            )
            record_audit(records, actor.user_id, "invitation.created", invitation_id)
        url = self.settings.public_url + "/invite#token=" + token
        if delivery == "email":
            self.delivery.send(email, url)
        return dict(
            id=invitation_id,
            url=url if delivery == "link" else None,
            expiresAt=stamp(now + self.settings.invitation_seconds),
            delivery=delivery,
        )

    def invitations(self, actor):
        actor.require("identity.invitations.read")
        return [
            {k: v for k, v in row.items() if k not in ("token_hash", "grants")}
            for row in self.repository.all("invitations")
        ]

    def revoke_invitation(self, actor, identity):
        actor.require("identity.invitations.manage")
        with self.repository.transaction() as records:
            found(records, "invitations", identity)
            records.change("invitations", identity, revoked=True)
            record_audit(records, actor.user_id, "invitation.revoked", identity)

    def accept(self, token, password, name, login, email):
        email, login = normalize_email(email), normalize_login(login)
        try:
            encoded = password_hash(password)
        except ValueError as exc:
            raise DomainError("invalid_input", str(exc)) from None
        try:
            with self.repository.transaction() as records:
                invite = records.one("invitations", token_hash=token_hash(token))
                if (
                    not invite
                    or invite["revoked"]
                    or invite["consumed_at"] is not None
                    or invite["expires_at"] <= time.time()
                ):
                    raise DomainError(
                        "invalid_input", "Invitation is invalid or expired"
                    )
                if invite["email"] and invite["email"] != email:
                    raise DomainError("invalid_input", "Email must match invitation")
                user = (
                    records.one("users", id=invite["user_id"])
                    if invite["user_id"]
                    else None
                )
                if user and (
                    user["status"] == "disabled"
                    or (invite["purpose"] == "enroll" and user["status"] != "invited")
                ):
                    raise DomainError(
                        "conflict", "Account cannot accept this invitation"
                    )
                identity = user["id"] if user else ident("user")
                if user:
                    records.change(
                        "users",
                        identity,
                        name=name,
                        email=email,
                        login=login,
                        password_hash=encoded,
                        status="active",
                        email_verified=invite["delivery"] == "email",
                        revision=user["revision"] + 1,
                    )
                else:
                    records.add(
                        "users",
                        id=identity,
                        name=name,
                        email=email,
                        login=login,
                        password_hash=encoded,
                        status="active",
                        is_admin=False,
                        telegram_id=None,
                        telegram_username=None,
                        email_verified=invite["delivery"] == "email",
                        created_at=time.time(),
                        last_seen_at=None,
                        revision=1,
                    )
                for grant in json.loads(invite["grants"]):
                    from .permissions import Principal

                    add_grant(
                        records, identity, grant, Principal(invite["created_by"], True)
                    )
                records.change(
                    "invitations",
                    invite["id"],
                    consumed_at=time.time(),
                    user_id=identity,
                )
                for session in records.all("sessions", user_id=identity):
                    records.change("sessions", session["id"], revoked=True)
                record_audit(records, identity, "invitation.accepted", invite["id"])
                return public_user(records, found(records, "users", identity))
        except IntegrityError:
            raise DomainError("conflict", "Email or login already exists") from None

    def telegram(self, actor, password, data=None):
        if data is not None:
            verified = verify_telegram(data, self.settings.telegram_bot_token)
        try:
            with self.repository.transaction() as records:
                user = found(records, "users", actor.user_id)
                if not verify_password(password, user["password_hash"]):
                    raise DomainError(
                        "unauthenticated", "Current password is incorrect"
                    )
                if data is not None:
                    if records.one("proofs", id=data["hash"]):
                        raise DomainError(
                            "conflict", "Telegram authorization already used"
                        )
                    records.add("proofs", id=data["hash"], created_at=time.time())
                records.change(
                    "users",
                    user["id"],
                    telegram_id=verified["id"] if data is not None else None,
                    telegram_username=verified.get("username")
                    if data is not None
                    else None,
                    revision=user["revision"] + 1,
                )
                record_audit(
                    records,
                    actor.user_id,
                    "telegram.linked" if data is not None else "telegram.unlinked",
                    actor.user_id,
                )
                return public_user(records, found(records, "users", actor.user_id))
        except IntegrityError:
            raise DomainError(
                "conflict", "Telegram account is already linked"
            ) from None
