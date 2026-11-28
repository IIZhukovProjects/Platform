"""Atomic host allocation and durable registration replay."""

import ipaddress
import json
import secrets
import time
from datetime import datetime, timezone
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError
from platform_backend.common.errors import DomainError
from .repository import hosts, jobs, settings, identifier


def register_host(store, name, incoming, labels, region, idempotency_key,*,enrollment_mode="automatic",actor=None):
    owner = None if actor is not None and actor.admin and actor.user_id == "service:control" and actor.session_id is None else actor
    kind="vps.enrollment.prepare" if enrollment_mode=="ssh-script" else "vps.onboard"
    network = store.network()
    request = {"name": name, "ssh": incoming, "labels": labels, "region": region}
    if enrollment_mode!="automatic":request["enrollmentMode"]=enrollment_mode
    import hashlib

    registry_key = "vps-create:" + hashlib.sha256(idempotency_key.encode()).hexdigest()
    try:
        with store.engine.begin() as c:
            if store.engine.dialect.name == "sqlite":
                c.exec_driver_sql("BEGIN IMMEDIATE")
            elif store.engine.dialect.name == "postgresql":
                c.exec_driver_sql("SELECT pg_advisory_xact_lock(721407)")
            saved = c.execute(
                select(settings.c.value).where(settings.c.key == registry_key)
            ).scalar_one_or_none()
            if saved:
                registration = store.decrypt(saved)
                if registration["request"] != request:
                    raise DomainError(
                        "conflict", "Idempotency key reused for different host input"
                    )
                job = dict(
                    c.execute(
                        select(jobs).where(jobs.c.id == registration["operationId"])
                    )
                    .mappings()
                    .one()
                )
            else:
                existing = (
                    c.execute(select(hosts).where(hosts.c.name == name))
                    .mappings()
                    .first()
                )
                if existing:
                    old = (
                        c.execute(
                            select(jobs).where(
                                jobs.c.idempotency
                                == existing["id"] + ":"+kind+":" + idempotency_key
                            )
                        )
                        .mappings()
                        .first()
                    )
                    credential = store.decrypt(existing["credential"])
                    if (
                        not old
                        or labels
                        or region
                        or any((credential.get(k) != v for k, v in incoming.items()))
                    ):
                        raise DomainError(
                            "conflict", "VPS name exists or idempotency payload differs"
                        )
                    job = dict(old)
                else:
                    used = set(c.execute(select(hosts.c.mesh_ip)).scalars())
                    pool = ipaddress.ip_network(network.get("mesh_cidr", store.config.mesh_cidr))
                    address = next(
                        (
                            str(pool[n])
                            for n in [1, *range(3, 254)]
                            if str(pool[n]) not in used
                        ),
                        None,
                    )
                    if not address:
                        raise DomainError("conflict", "Private network exhausted")
                    ident = identifier("vps")
                    public = {
                        "sshHost": incoming["ssh_host"],
                        "sshPort": incoming["ssh_port"],
                        "sshUser": incoming["ssh_user"],
                        "agentUrl": None,
                        "enrollmentMode": enrollment_mode,
                        "labels": labels,
                        "region": region,
                        "createdAt": datetime.fromtimestamp(time.time(), timezone.utc)
                        .isoformat()
                        .replace("+00:00", "Z"),
                    }
                    c.execute(
                        insert(hosts).values(
                            id=ident,
                            name=name,
                            mesh_ip=address,
                            status="preparing",
                            public=json.dumps(public),
                            credential=store.encrypt(
                                {
                                    **incoming,
                                    "agent_token": secrets.token_urlsafe(48),
                                }
                            ),
                            observation="{}",
                            updated_at=time.time(),
                        )
                    )
                    job = store.enqueue(
                        ident, kind, {}, idempotency_key, connection=c, actor=owner
                    )
                c.execute(
                    insert(settings).values(
                        key=registry_key,
                        value=store.encrypt(
                            {"request": request, "operationId": job["id"]}
                        ),
                    )
                )
    except IntegrityError:
        raise DomainError("conflict", "Concurrent host allocation conflict; retry")
    return job
