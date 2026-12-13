"""Private opt-in delivery for the single, secret-backed Platform bot."""

from hashlib import sha256
from uuid import uuid4

from sqlalchemy import (Boolean, BigInteger, Column, Float, ForeignKey, Index,
                        String, Table, UniqueConstraint, delete, insert, select, update)
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import metadata
from platform_backend.modules.identity.repository import users
from platform_backend.modules.projects.repository import applications, projects
from .alert_repository import chats, links
from .models import MonitoringConfiguration


def account():
    return Column("user_id", ForeignKey(users.c.id, ondelete="CASCADE"), primary_key=True)


def project():
    return Column("project_id", ForeignKey(projects.c.id, ondelete="CASCADE"), primary_key=True)


def lease_columns():
    return (Column("next_at", Float, nullable=False, default=0),
            Column("lease_until", Float, nullable=False, default=0),
            Column("lease", String))


profiles = Table("telegram_profiles", metadata, account(),
                 Column("enabled", Boolean, nullable=False))
topics = Table("telegram_project_preferences", metadata, account(), project(),
               Column("alerts", Boolean, nullable=False),
               Column("releases", Boolean, nullable=False))
bots = Table("telegram_native_poll", metadata, Column("id", String, primary_key=True),
             Column("username", String, nullable=False),
             Column("offset", BigInteger, nullable=False, default=0),
             Column("last_update_at", Float, nullable=False, default=0),
             Column("error", String), *lease_columns())
events = Table("telegram_private_events", metadata, Column("id", String, primary_key=True),
               Column("user_id", ForeignKey(users.c.id, ondelete="CASCADE"), nullable=False),
               Column("project_id", ForeignKey(projects.c.id, ondelete="CASCADE"), nullable=False),
               Column("binding", String, nullable=False), Column("revision", BigInteger, nullable=False),
               Column("topic", String, nullable=False), Column("event", String, nullable=False),
               Column("message", String, nullable=False), Column("missing_since", Float),
               Column("status", String, default="queued"),
               Column("created_at", Float, nullable=False), Column("attempts", BigInteger, default=0),
               *lease_columns(), UniqueConstraint("user_id", "project_id", "topic", "event"),
               Index("ix_telegram_private_due", "status", "next_at"))
TABLES = (profiles, topics, bots, events)


def platform_bot(connection):
    # MonitoringRepository.save enforces a single global installation. Fail
    # closed on inconsistent legacy data instead of selecting an arbitrary bot.
    from .monitoring_repository import monitoring
    rows = connection.execute(select(monitoring.c.zone_id, monitoring.c.payload).limit(2)).all()
    if not rows:
        return None
    if len(rows) != 1:
        raise DomainError("conflict", "Ambiguous Platform bot configuration")
    config = MonitoringConfiguration.model_validate_json(rows[0].payload)
    if rows[0].zone_id != config.zoneId:
        raise DomainError("conflict", "Platform bot zone mismatch")
    return config


def binding(config):
    # A rotated reference must never inherit an old bot's chat or pending links.
    fields = (config.zoneId, config.telegramTokenSecretRef, config.telegramSecretVersion)
    return "native-" + sha256(repr(fields).encode()).hexdigest()


def live(config):
    from .monitoring_tokens import reference_delivery_enabled
    return (config.telegramConfigured and reference_delivery_enabled(config)
            and not config.telegramError and config.telegramRevision == config.telegramAppliedRevision)


def settings(repository, config, user, project_id=None):
    key = binding(config)
    with repository.engine.connect() as c:
        enabled = c.scalar(select(profiles.c.enabled).where(profiles.c.user_id == user))
        name = c.scalar(select(bots.c.username).where(bots.c.id == key))
        connected = c.scalar(select(chats.c.user_id).where(
            chats.c.user_id == user, chats.c.bot_id == key)) is not None
        result = dict(mode="alertmanager", configured=bool(config.telegramConfigured and
                      config.telegramTokenSecretRef), paused=not live(config), available=live(config),
                      botUsername=name, enabled=bool(enabled), connected=connected)
        if project_id:
            row = c.execute(select(topics).where(topics.c.user_id == user,
                                                topics.c.project_id == project_id)).mappings().first()
            result.update(subscribed=bool(row and row["alerts"]),
                          releasesEnabled=bool(row and row["releases"]))
        return result


def cancel(c, user, *conditions):
    c.execute(update(events).where(events.c.user_id == user, events.c.status == "queued",
                                   *conditions).values(status="skipped", lease=None, lease_until=0))


def preference(repository, user, enabled, project_id=None, releases=None):
    with repository.write() as c:
        if project_id is None:
            c.execute(delete(profiles).where(profiles.c.user_id == user))
            c.execute(insert(profiles).values(user_id=user, enabled=enabled))
            if not enabled:
                cancel(c, user)
            return
        where = (topics.c.user_id == user, topics.c.project_id == project_id)
        if enabled is None:
            enabled = bool(c.scalar(select(topics.c.alerts).where(*where)))
        if releases is None:
            releases = bool(c.scalar(select(topics.c.releases).where(*where)))
        c.execute(delete(topics).where(*where))
        if enabled or releases:
            c.execute(insert(topics).values(user_id=user, project_id=project_id,
                                           alerts=enabled, releases=releases))
        for kind, selected in (("alerts", enabled), ("releases", releases)):
            if not selected:
                cancel(c, user, events.c.project_id == project_id, events.c.topic == kind)


def remember_bot(repository, key, username):
    with repository.write() as c:
        if c.scalar(select(bots.c.id).where(bots.c.id == key)):
            c.execute(update(bots).where(bots.c.id == key).values(username=username))
        else:
            c.execute(insert(bots).values(id=key, username=username))


def recipients(config, topic):
    return (select(topics.c.user_id, topics.c.project_id, projects.c.observability_zone_id,
                   projects.c.slug).select_from(topics.join(profiles, profiles.c.user_id == topics.c.user_id)
                   .join(chats, chats.c.user_id == topics.c.user_id)
                   .join(projects, projects.c.id == topics.c.project_id))
            .where(profiles.c.enabled.is_(True), topics.c[topic].is_(True),
                   chats.c.bot_id == binding(config)))


def enqueue(c, config, user, project_id, topic, event, message, now):
    c.execute(insert(events).values(id=uuid4().hex, user_id=user, project_id=project_id,
              binding=binding(config), revision=config.telegramRevision, topic=topic,
              event=event, message=message, created_at=now))


def release_finished(c, op):
    """Called under the delivery writer lock, in the same commit as the terminal job."""
    if op["kind"] not in ("deploy", "rollback") or op["status"] not in (
            "succeeded", "failed", "needs_attention"):
        return
    config = platform_bot(c)
    if not config or not live(config):
        return
    app = c.execute(select(applications.c.project_id, applications.c.slug)
                    .where(applications.c.id == op["applicationId"])).first()
    if not app:
        return
    for row in c.execute(recipients(config, "releases").where(topics.c.project_id == app.project_id)):
        label = "Выкладка" if op["kind"] == "deploy" else "Откат"
        message = f"{label} {row.slug}/{app.slug} · {op['status']} · {op['id']}"
        enqueue(c, config, row.user_id, row.project_id, "releases", op['id'], message, op['finishedAt'])


def authorized(worker, user, project_id, topic):
    from .alerts import RECEIVE
    try:
        actor = worker.identity.principal(user)
    except DomainError:
        return False
    permission = "application.read" if topic == "releases" else "observability.read"
    return actor.allows(RECEIVE, [project_id]) and actor.allows(permission, [project_id])


def current(worker, config):
    with worker.store.engine.connect() as c:
        latest = platform_bot(c)
    return (latest and live(latest) and binding(config) == binding(latest)
            and config.telegramRevision == latest.telegramRevision)


def poll(worker, config):
    from .alert_worker import update_proofs
    from .monitoring_tokens import reveal_token
    key = binding(config)
    now = worker.clock()
    waiting = select(links.c.user_id).where(links.c.bot_id == key, links.c.expires_at > now).exists()
    row = worker.repository.claim(bots, now, (bots.c.id == key) & waiting, duration=30)
    if not row or not current(worker, config):
        return
    token = reveal_token(worker.store, config)
    offset = row["offset"] if now - row["last_update_at"] < 86400 else 0
    updates = worker.service.bot.updates(token, offset)
    new_offset, proofs = update_proofs(updates, offset)
    if current(worker, config):
        worker.repository.record_updates(dict(row, bot_id=key), new_offset, proofs,
                                         worker.clock(), bool(updates), source=bots)


def collect_alerts(worker, config):
    from .active_alerts import read_active_alerts
    with worker.store.engine.connect() as c:
        audience = list(c.execute(recipients(config, "alerts").where(
            projects.c.observability_zone_id == config.zoneId)))
    groups = {}
    for row in audience:
        if authorized(worker, row.user_id, row.project_id, "alerts"):
            groups.setdefault(row.project_id, []).append(row)
    for project_id, members in groups.items():
        observed = worker.clock()
        try:
            active = read_active_alerts(worker.queries, config.zoneId, project_id=project_id)
        except DomainError:
            continue
        firing = {a.id: a for a in active if a.projectId == project_id and a.state == "firing"}
        with worker.repository.write() as c:
            latest = platform_bot(c)
            if not latest or not live(latest) or binding(config) != binding(latest) or (
                    config.telegramRevision != latest.telegramRevision):
                return
            # Keep one receipt per firing cycle, including failures and opt-outs.
            scope = (events.c.project_id == project_id, events.c.topic == "alerts")
            # A single empty or lagging replica response cannot reset a firing
            # cycle. Confirm absence on a second successful poll after two minutes.
            absent = (*scope, events.c.event.not_in(list(firing)), events.c.created_at <= observed,
                      events.c.lease_until <= observed)
            c.execute(delete(events).where(*absent, events.c.missing_since <= observed - 120))
            c.execute(update(events).where(*absent, events.c.missing_since.is_(None))
                      .values(missing_since=observed))
            if firing:
                c.execute(update(events).where(*scope, events.c.event.in_(list(firing)),
                                               events.c.missing_since.is_not(None)).values(missing_since=None))
            seen = set(c.execute(select(events.c.user_id, events.c.event).where(*scope)))
            for row in members:
                for ident, alert in firing.items():
                    if (row.user_id, ident) not in seen:
                        message = f"{row.slug} · {alert.severity} · {alert.name[:200]}"
                        enqueue(c, config, row.user_id, project_id, "alerts", ident, message, worker.clock())


def notify(worker, config):
    from .monitoring_tokens import reveal_token
    from platform_backend.infrastructure.telegram_alerts import TelegramError
    now = worker.clock()
    row = worker.repository.claim(events, now, (events.c.status == "queued") & events.c.missing_since.is_(None), duration=45)
    if not row:
        return
    def finish(status, **extra):
        worker.repository.finish(events, row, status=status, **extra)
    user, project_id, topic = row["user_id"], row["project_id"], row["topic"]
    if (row["binding"] != binding(config) or row["revision"] != config.telegramRevision
            or now - row["created_at"] > 86400 or not authorized(worker, user, project_id, topic)):
        return finish("skipped")
    if not current(worker, config):
        return finish("skipped")
    token = reveal_token(worker.store, config)
    query = recipients(config, topic).where(topics.c.user_id == user, topics.c.project_id == project_id)
    if topic == "alerts":
        query = query.where(projects.c.observability_zone_id == config.zoneId)
    with worker.store.engine.connect() as c:
        chat = c.scalar(query.with_only_columns(chats.c.chat_id).where(
            select(events.c.id).where(events.c.id == row["id"], events.c.lease == row["lease"]).exists()))
    if not chat or not current(worker, config):
        return finish("skipped")
    try:
        worker.service.bot.send(token, chat, row["message"])
    except TelegramError as exc:
        attempts = row["attempts"] + 1
        if exc.retryable and attempts < 8:
            return finish("queued", attempts=attempts, next_at=now+max(exc.retry_after, min(3600, 5*2**attempts)))
        return finish("failed", attempts=attempts)
    finish("sent")
