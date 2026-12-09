"""Live role evaluation; sessions do not cache permissions."""

import json
from .permissions import Principal


def principal_for(records, user, session=None, *, memberships=None, roles=None):
    grants = []
    admin = bool(user['is_admin'])
    if memberships is None or roles is None:
        rows = records.role_grants(user['id'])
    else:
        rows = [dict(scope_type=m['scope_type'], project_id=m['project_id'],
                     role_key=roles[m['role_id']]['key'],
                     permissions=roles[m['role_id']]['permissions'])
                for m in memberships if m['status']=='active' and m['role_id'] in roles]
    for row in rows:
        if row['role_key'] == 'administrator' and row['scope_type'] == 'platform':
            admin = True
        grants.append((row['scope_type'], row['project_id'] or None,
                       tuple(json.loads(row['permissions']))))
    return Principal(user['id'], admin, tuple(grants),
        session['id'] if session else None, session['csrf'] if session else None)


def public_user(records, user, *, memberships=None, roles=None, principal=None):
    if memberships is None:
        memberships = records.all("memberships", user_id=user["id"])
    principal = principal or principal_for(records, user, memberships=memberships, roles=roles)
    return dict(
        id=user["id"],
        name=user["name"],
        login=user["login"],
        email=user["email"],
        avatarUrl=None,
        status=user["status"],
        platformRole="administrator" if principal.admin else "member",
        membershipIds=[m["id"] for m in memberships],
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
