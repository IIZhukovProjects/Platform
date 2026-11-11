"""Live role evaluation; sessions do not cache permissions."""

import json
from .permissions import Principal


def principal_for(records, user, session=None):
    grants = []
    admin = bool(user["is_admin"])
    for membership in records.all("memberships", user_id=user["id"], status="active"):
        role = records.one("roles", id=membership["role_id"])
        if role is None:
            continue
        if role["key"] == "administrator" and membership["scope_type"] == "platform":
            admin = True
        grants.append(
            (
                membership["scope_type"],
                membership["project_id"] or None,
                tuple(json.loads(role["permissions"])),
            )
        )
    return Principal(
        user["id"],
        admin,
        tuple(grants),
        session["id"] if session else None,
        session["csrf"] if session else None,
    )


def public_user(records, user):
    principal = principal_for(records, user)
    return dict(
        id=user["id"],
        name=user["name"],
        login=user["login"],
        email=user["email"],
        avatarUrl=None,
        status=user["status"],
        platformRole="administrator" if principal.admin else "member",
        membershipIds=[m["id"] for m in records.all("memberships", user_id=user["id"])],
        telegram={"id": user["telegram_id"], "username": user["telegram_username"]}
        if user["telegram_id"]
        else None,
        emailVerified=user["email_verified"],
        lastSeenAt=stamp(user["last_seen_at"]),
        createdAt=stamp(user["created_at"]),
        revision=user["revision"],
        allowedActions=[],
    )


def stamp(value):
    from datetime import datetime, timezone

    return (
        datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
        if value is not None
        else None
    )


def public_role(role):
    return dict(
        id=role["id"],
        key=role["key"],
        name=role["name"],
        description=role["description"],
        scopeTypes=json.loads(role["scope_types"]),
        permissions=json.loads(role["permissions"]),
        builtIn=role["built_in"],
    )


def public_membership(row):
    return dict(
        id=row["id"],
        userId=row["user_id"],
        roleId=row["role_id"],
        scope={"type": row["scope_type"], "projectId": row["project_id"] or None},
        status=row["status"],
        createdAt=stamp(row["created_at"]),
        revision=row["revision"],
    )
