"""Durable rule evaluation, Telegram linking and per-user delivery across replicas."""

import json
from contextlib import contextmanager
from uuid import uuid4

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import metadata
from platform_backend.modules.identity.repository import users
from platform_backend.modules.projects.repository import projects
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    delete,
    insert,
    select,
    update,
)

from .alert_models import AlertRule

rules = Table(
    "observability_alert_rules",
    metadata,
    Column("id", String, primary_key=True),
    Column(
        "project_id",
        ForeignKey(projects.c.id, ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("definition", Text, nullable=False),
    Column("revision", Integer, nullable=False),
    Column("enabled", Boolean, nullable=False),
    Column("next_at", Float, nullable=False),
    Column("lease_until", Float, nullable=False, default=0),
    Column("lease", String),
    Column("state", String, nullable=False, default="normal"),
    Column("evaluation", String, nullable=False, default="waiting"),
    Column("pending_at", Float),
    Column("evaluated_at", Float),
    Column("value", Float),
    Column("cycle", String),
    Index("ix_alert_rule_due", "enabled", "next_at"),
)
subscriptions = Table(
    "observability_alert_subscriptions",
    metadata,
    Column(
        "project_id", ForeignKey(projects.c.id, ondelete="CASCADE"), primary_key=True
    ),
    Column("user_id", ForeignKey(users.c.id, ondelete="CASCADE"), primary_key=True),
)
deliveries = Table(
    "observability_alert_deliveries",
    metadata,
    Column("id", String, primary_key=True),
    Column("rule_id", ForeignKey(rules.c.id, ondelete="CASCADE"), nullable=False),
    Column("user_id", ForeignKey(users.c.id, ondelete="CASCADE"), nullable=False),
    Column("cycle", String, nullable=False),
    Column("event", String, nullable=False),
    Column("message", Text, nullable=False),
    Column("status", String, nullable=False, default="queued"),
    Column("attempts", Integer, nullable=False, default=0),
    Column("created_at", Float, nullable=False),
    Column("next_at", Float, nullable=False),
    Column("lease_until", Float, nullable=False, default=0),
    Column("lease", String),
    UniqueConstraint("rule_id", "user_id", "cycle", "event"),
    Index("ix_alert_delivery_due", "status", "next_at"),
)
channel = Table(
    "observability_alert_telegram_channel",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("bot_id", String, nullable=False),
    Column("username", String, nullable=False),
    Column("credential", Text, nullable=False),
    Column("enabled", Boolean, nullable=False),
    Column("offset", BigInteger, nullable=False, default=0),
    Column("last_update_at", Float, nullable=False, default=0),
    Column("next_at", Float, nullable=False, default=0),
    Column("lease_until", Float, nullable=False, default=0),
    Column("lease", String),
    Column("error", String),
)
chats = Table(
    "observability_alert_telegram_chats",
    metadata,
    Column("user_id", ForeignKey(users.c.id, ondelete="CASCADE"), primary_key=True),
    Column("bot_id", String, nullable=False),
    Column("chat_id", String, nullable=False),
    UniqueConstraint("bot_id", "chat_id"),
)
links = Table(
    "observability_alert_telegram_links",
    metadata,
    Column("user_id", ForeignKey(users.c.id, ondelete="CASCADE"), primary_key=True),
    Column("proof", String, nullable=False, unique=True),
    Column("bot_id", String, nullable=False),
    Column("expires_at", Float, nullable=False),
)
TABLES = (rules, subscriptions, deliveries, channel, chats, links)


def public_rule(row):
    return AlertRule.model_validate(
        {
            **json.loads(row["definition"]),
            "id": row["id"],
            "projectId": row["project_id"],
            "revision": row["revision"],
            "state": row["state"],
            "evaluation": row["evaluation"],
            "evaluatedAt": row["evaluated_at"],
            "value": row["value"],
        }
    )


def rule_row(connection, project, identity):
    row = (
        connection.execute(
            select(rules).where(
                rules.c.project_id == project,
                rules.c.id == identity,
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise DomainError("not_found", "Alert rule not found")
    return row


class AlertRepository:
    def __init__(self, engine):
        self.engine = engine

    @contextmanager
    def write(self):
        with self.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.exec_driver_sql("SELECT pg_advisory_xact_lock(721423)")
            elif connection.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            yield connection

    def summaries(self, project_ids):
        from .alert_models import AlertSummary
        from sqlalchemy import cast, func
        if not project_ids:
            return []
        with self.engine.connect() as connection:
            if connection.dialect.name == 'postgresql':
                from sqlalchemy.dialects.postgresql import JSONB
                name = cast(rules.c.definition, JSONB)['name'].astext
            else:
                name = func.json_extract(rules.c.definition, '$.name')
            query = select(rules.c.id, rules.c.enabled, rules.c.project_id.label('projectId'),
                name.label('name'), rules.c.state, rules.c.evaluation,
                rules.c.evaluated_at.label('evaluatedAt'), rules.c.value).where(
                    rules.c.project_id.in_(project_ids)).order_by(rules.c.id)
            return [AlertSummary.model_validate(row) for row in connection.execute(query).mappings()]

    def list_rules(self, project):
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(rules)
                .where(
                    rules.c.project_id == project,
                )
                .order_by(rules.c.id)
            ).mappings()
            return [public_rule(row) for row in rows]

    def save_rule(self, project, definition, now, *, identity=None, revision=None):
        values = {
            "definition": definition.model_dump_json(),
            "enabled": definition.enabled,
            "next_at": now,
            "lease_until": 0,
            "lease": None,
            "state": "normal",
            "evaluation": "waiting",
            "pending_at": None,
            "evaluated_at": None,
            "value": None,
            "cycle": None,
        }
        with self.write() as connection:
            if identity is None:
                identity = "alert_" + uuid4().hex
                connection.execute(
                    insert(rules).values(
                        **values,
                        project_id=project,
                        id=identity,
                        revision=1,
                    )
                )
            else:
                previous = rule_row(connection, project, identity)
                if previous["revision"] != revision:
                    raise DomainError("revision_mismatch", "Alert rule changed; reload")
                if previous["definition"] == values["definition"]:
                    return public_rule(previous)
                connection.execute(
                    update(rules)
                    .where(rules.c.id == identity)
                    .values(
                        **values,
                        revision=revision + 1,
                    )
                )
                self.cancel_deliveries(connection, identity)
            return public_rule(rule_row(connection, project, identity))

    def delete_rule(self, project, identity, revision):
        with self.write() as connection:
            if rule_row(connection, project, identity)["revision"] != revision:
                raise DomainError("revision_mismatch", "Alert rule changed; reload")
            connection.execute(
                delete(deliveries).where(deliveries.c.rule_id == identity)
            )
            connection.execute(delete(rules).where(rules.c.id == identity))

    @staticmethod
    def cancel_deliveries(connection, identity):
        connection.execute(
            update(deliveries)
            .where(
                deliveries.c.rule_id == identity,
                deliveries.c.status == "queued",
            )
            .values(status="skipped", lease=None, lease_until=0)
        )

    def has_subscription(self, project, user):
        with self.engine.connect() as connection:
            return bool(
                connection.scalar(
                    select(subscriptions.c.user_id).where(
                        subscriptions.c.project_id == project,
                        subscriptions.c.user_id == user,
                    )
                )
            )

    def subscribe(self, project, user, enabled):
        with self.write() as connection:
            match = (
                subscriptions.c.project_id == project,
                subscriptions.c.user_id == user,
            )
            if enabled:
                if not connection.scalar(select(subscriptions.c.user_id).where(*match)):
                    connection.execute(
                        insert(subscriptions).values(project_id=project, user_id=user)
                    )
            else:
                connection.execute(delete(subscriptions).where(*match))
                connection.execute(
                    update(deliveries)
                    .where(
                        deliveries.c.user_id == user,
                        deliveries.c.status == "queued",
                        deliveries.c.rule_id.in_(
                            select(rules.c.id).where(rules.c.project_id == project)
                        ),
                    )
                    .values(status="skipped", lease=None, lease_until=0)
                )

    def claim(self, table, now, eligible, *, duration=90):
        with self.write() as connection:
            row = (
                connection.execute(
                    select(table)
                    .where(
                        eligible,
                        table.c.next_at <= now,
                        table.c.lease_until <= now,
                    )
                    .order_by(table.c.next_at, table.c.id)
                    .limit(1)
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            lease = uuid4().hex
            connection.execute(
                update(table)
                .where(table.c.id == row["id"])
                .values(
                    lease=lease,
                    lease_until=now + duration,
                )
            )
            return {**row, "lease": lease}

    def apply_result(self, rule, state, event, message, now):
        with self.write() as connection:
            changed = connection.execute(
                update(rules)
                .where(
                    rules.c.id == rule["id"],
                    rules.c.lease == rule["lease"],
                )
                .values(**state, lease=None, lease_until=0)
            )
            if not changed.rowcount or not event:
                return
            recipients = connection.execute(
                select(subscriptions.c.user_id).where(
                    subscriptions.c.project_id == rule["project_id"],
                )
            ).scalars()
            cycle = state["cycle"] if event == "firing" else rule["cycle"]
            records = [
                {
                    "id": uuid4().hex,
                    "rule_id": rule["id"],
                    "user_id": user,
                    "cycle": cycle,
                    "event": event,
                    "message": message,
                    "created_at": now,
                    "next_at": now,
                }
                for user in recipients
            ]
            if records:
                connection.execute(insert(deliveries), records)

    def finish(self, table, row, **values):
        with self.write() as connection:
            connection.execute(
                update(table)
                .where(
                    table.c.id == row["id"],
                    table.c.lease == row["lease"],
                )
                .values(**values, lease=None, lease_until=0)
            )

    def delivery_context(self, delivery):
        with self.engine.connect() as connection:
            return connection.execute(
                select(rules.c.project_id)
                .select_from(
                    rules.join(
                        subscriptions, rules.c.project_id == subscriptions.c.project_id
                    ).join(deliveries, deliveries.c.rule_id == rules.c.id)
                )
                .where(
                    rules.c.enabled.is_(True),
                    subscriptions.c.user_id == delivery["user_id"],
                    deliveries.c.id == delivery["id"],
                    deliveries.c.lease == delivery["lease"],
                )
            ).scalar_one_or_none()

    def firing_status(self, delivery):
        with self.engine.connect() as connection:
            return connection.scalar(
                select(deliveries.c.status).where(
                    deliveries.c.rule_id == delivery["rule_id"],
                    deliveries.c.user_id == delivery["user_id"],
                    deliveries.c.cycle == delivery["cycle"],
                    deliveries.c.event == "firing",
                )
            )

    def prune(self, now):
        with self.write() as connection:
            from .personal_notifications import events, topics
            connection.execute(delete(links).where(links.c.expires_at < now))
            # Hold the deduplication marker for an ongoing alert while subscribed.
            subscribed = select(topics.c.user_id).where(
                topics.c.user_id == events.c.user_id, topics.c.project_id == events.c.project_id,
                topics.c.alerts.is_(True)).exists()
            connection.execute(delete(events).where(
                events.c.created_at < now - 14 * 86400,
                (events.c.topic == "releases") | ~subscribed,
            ))
            connection.execute(
                delete(deliveries).where(
                    deliveries.c.created_at < now - 14 * 86400,
                    deliveries.c.event == "resolved",
                    deliveries.c.status != "queued",
                )
            )
            connection.execute(
                delete(deliveries).where(
                    deliveries.c.created_at < now - 14 * 86400,
                    deliveries.c.event == "firing",
                    deliveries.c.status != "queued",
                    ~deliveries.c.cycle.in_(
                        select(rules.c.cycle).where(rules.c.cycle.is_not(None))
                    ),
                )
            )

    def telegram(self):
        with self.engine.connect() as connection:
            return (
                connection.execute(select(channel).where(channel.c.id == 1))
                .mappings()
                .one_or_none()
            )

    def save_telegram(self, bot_id, username, credential):
        with self.write() as connection:
            previous = (
                connection.execute(select(channel).where(channel.c.id == 1))
                .mappings()
                .one_or_none()
            )
            values = {
                "bot_id": bot_id,
                "username": username,
                "credential": credential,
                "enabled": True,
                "error": None,
                "lease": None,
                "lease_until": 0,
                "next_at": 0,
            }
            if previous is None:
                connection.execute(insert(channel).values(id=1, **values))
            else:
                if previous["bot_id"] != bot_id:
                    values.update(offset=0, last_update_at=0)
                    connection.execute(delete(links))
                    connection.execute(delete(chats))
                    connection.execute(
                        update(deliveries)
                        .where(deliveries.c.status == "queued")
                        .values(
                            status="skipped",
                            lease=None,
                            lease_until=0,
                        )
                    )
                connection.execute(
                    update(channel).where(channel.c.id == 1).values(**values)
                )

    def disable_telegram(self):
        with self.write() as connection:
            connection.execute(
                update(channel)
                .where(channel.c.id == 1)
                .values(
                    enabled=False,
                    lease=None,
                    lease_until=0,
                )
            )
            connection.execute(delete(links))
            connection.execute(
                update(deliveries)
                .where(deliveries.c.status == "queued")
                .values(
                    status="skipped",
                    lease=None,
                    lease_until=0,
                )
            )

    def enable_telegram(self):
        with self.write() as connection:
            if connection.scalar(select(channel.c.id).where(channel.c.id == 1)) is None:
                raise DomainError('conflict', 'Configure a Telegram bot first')
            connection.execute(update(channel).where(channel.c.id == 1)
                               .values(enabled=True, error=None, next_at=0))

    def telegram_chat(self, user, bot_id):
        with self.engine.connect() as connection:
            return connection.scalar(
                select(chats.c.chat_id).where(
                    chats.c.user_id == user,
                    chats.c.bot_id == bot_id,
                )
            )

    def new_link(self, user, bot_id, proof, expires):
        with self.write() as connection:
            connection.execute(delete(links).where(links.c.user_id == user))
            connection.execute(
                insert(links).values(
                    user_id=user,
                    bot_id=bot_id,
                    proof=proof,
                    expires_at=expires,
                )
            )

    def unlink(self, user):
        from .personal_notifications import cancel, profiles, topics
        with self.write() as connection:
            cancel(connection, user)
            connection.execute(delete(profiles).where(profiles.c.user_id == user))
            connection.execute(delete(topics).where(topics.c.user_id == user))
            connection.execute(delete(links).where(links.c.user_id == user))
            connection.execute(delete(chats).where(chats.c.user_id == user))
            connection.execute(
                update(deliveries)
                .where(
                    deliveries.c.user_id == user,
                    deliveries.c.status == "queued",
                )
                .values(status="skipped", lease=None, lease_until=0)
            )

    def record_updates(self, row, offset, proofs, now, received, *, source=channel):
        with self.write() as connection:
            changed = connection.execute(
                update(source)
                .where(
                    source.c.id == row["id"],
                    source.c.lease == row["lease"],
                )
                .values(
                    offset=offset,
                    last_update_at=now if received else row["last_update_at"],
                    next_at=now + 5,
                    lease=None,
                    lease_until=0,
                    error=None,
                )
            )
            if not changed.rowcount:
                return
            for proof, chat in proofs:
                user = connection.scalar(
                    select(links.c.user_id).where(
                        links.c.proof == proof,
                        links.c.bot_id == row["bot_id"],
                        links.c.expires_at > now,
                    )
                )
                if not user:
                    continue
                connection.execute(delete(links).where(links.c.user_id == user))
                occupied = connection.scalar(
                    select(chats.c.user_id).where(
                        chats.c.bot_id == row["bot_id"],
                        chats.c.chat_id == chat,
                        chats.c.user_id != user,
                    )
                )
                if occupied or not connection.scalar(
                    select(users.c.id).where(
                        users.c.id == user,
                        users.c.status == "active",
                    )
                ):
                    continue
                connection.execute(delete(chats).where(chats.c.user_id == user))
                connection.execute(
                    insert(chats).values(
                        user_id=user, bot_id=row["bot_id"], chat_id=chat
                    )
                )
