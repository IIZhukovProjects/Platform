"""Project alert rules, self-subscription and private Telegram chat onboarding."""

import re
import secrets
import time
from urllib.parse import quote

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.telegram_alerts import (
    TelegramError,
    proxy_endpoint,
)
from platform_backend.modules.identity.passwords import token_hash

MANAGE = "observability.alerts.manage"
RECEIVE = "observability.alerts.receive"
CHANNELS = "observability.alerts.channels.manage"
TOKEN = re.compile(r"[1-9][0-9]{0,19}:[A-Za-z0-9_-]{20,120}")
BOT_NAME = re.compile(r"[a-zA-Z0-9_]{5,32}")


class AlertService:
    def __init__(self, repository, zones, store, bot):
        self.repository, self.zones, self.store, self.bot = (
            repository,
            zones,
            store,
            bot,
        )

    def overview(self, actor):
        from .alert_models import ProjectMonitor
        from .models import ProjectObservabilityZone
        visible = [(project, zone) for project, zone in self.zones.projects.observability_projects()
                   if any(actor.allows(action, [project.id])
                          for action in ('observability.read', MANAGE, RECEIVE))]
        grouped = {p.id: [] for p, _ in visible}
        for rule in self.repository.summaries(tuple(grouped)):
            grouped[rule.projectId].append(rule)
        return [ProjectMonitor(projectId=p.id,
                    projectName=p.name if actor.allows('project.read', [p.id]) else p.id,
                    assignment=(ProjectObservabilityZone(projectId=p.id, zoneId=zone)
                        if actor.allows('observability.read', [p.id]) else None),
                    alerts=grouped[p.id]) for p, zone in visible]

    def project_zone(self, project):
        with self.zones.projects.transaction() as records:
            return records.observability_zone(project)

    def listing(self, actor, project):
        if not any(
            actor.allows(action, [project])
            for action in ("observability.read", MANAGE, RECEIVE)
        ):
            actor.require("observability.read", [project])
        self.project_zone(project)
        return self.repository.list_rules(project)

    def save(self, actor, project, definition, **revision):
        actor.require(MANAGE, [project])
        if not self.project_zone(project):
            raise DomainError(
                "conflict", "Assign an observability zone before configuring alerts"
            )
        from .repository import MonitoringRepository
        if MonitoringRepository(self.store).get(self.project_zone(project)) is not None:
            raise DomainError("conflict", "Alerts are managed by native Prometheus/Alertmanager for this zone")
        if len(definition.query.encode()) > 4096:
            raise DomainError("invalid_input", "PromQL query exceeds 4096 bytes")
        return self.repository.save_rule(project, definition, time.time(), **revision)

    def delete(self, actor, project, identity, revision):
        actor.require(MANAGE, [project])
        self.repository.delete_rule(project, identity, revision)

    @staticmethod
    def account(actor):
        if not actor.session_id:
            raise DomainError("forbidden", "A signed-in user account is required")
        return actor.user_id

    def native(self):
        from .personal_notifications import platform_bot
        with self.store.engine.connect() as connection:
            return platform_bot(connection)

    def personal_enabled(self, actor, enabled):
        from .personal_notifications import preference, settings
        user = self.account(actor)
        config = self.native()
        if not config:
            raise DomainError("conflict", "Personal settings require the Platform bot")
        preference(self.repository, user, enabled)
        return settings(self.repository, config, user)

    def subscription(self, actor, project, enabled=None, releases=None):
        actor.require(RECEIVE, [project])
        user = self.account(actor)
        self.project_zone(project)
        native = self.native()
        if native:
            from .personal_notifications import preference, settings
            if enabled is not None or releases is not None:
                if enabled:
                    actor.require("observability.read", [project])
                if releases:
                    actor.require("application.read", [project])
                preference(self.repository, user, enabled, project, releases)
            return settings(self.repository, native, user, project)
        if releases is not None:
            raise DomainError("conflict", "Release messages require the Platform bot")
        connection = self.chat(actor)
        if enabled is True and not connection["connected"]:
            raise DomainError(
                "conflict", "Connect Telegram in your Platform profile first"
            )
        if enabled is not None:
            self.repository.subscribe(project, user, enabled)
        return {
            **connection,
            "subscribed": self.repository.has_subscription(project, user),
        }

    def channel(self, actor):
        actor.require(CHANNELS)
        from .repository import MonitoringRepository
        native = MonitoringRepository(self.store).list()
        if native:
            config = native[0]
            return dict(enabled=config.telegramEnabled, configured=config.telegramConfigured,
                mode='alertmanager', revision=config.telegramRevision,
                pending=config.telegramRevision != config.telegramAppliedRevision and not config.telegramError,
                botUsername=None, error=config.telegramError, usesProxy=False)
        row = self.repository.telegram()
        return {
            'mode': 'legacy', 'revision': 0, 'pending': False, 'configured': bool(row),
            "enabled": bool(row and row["enabled"]),
            "botUsername": row["username"] if row else None,
            "error": row["error"] if row and row["enabled"] else None,
            "usesProxy": bool(
                row and self.store.decrypt(row["credential"]).get("proxyUrl")
            ),
        }

    def set_channel_enabled(self, actor, enabled, revision):
        actor.require(CHANNELS)
        from .repository import MonitoringRepository
        repository = MonitoringRepository(self.store)
        native = repository.list()
        if native:
            config = repository.set_telegram(native[0].zoneId, enabled, revision, actor)
            from platform_backend.modules.vps.service import audit
            audit(self.store, config.vpsId, 'observability.telegram.delivery',
                  actor=actor.user_id, details={'enabled': enabled, 'revision': config.telegramRevision})
        elif enabled:
            self.repository.enable_telegram()
        else:
            self.repository.disable_telegram()
        return self.channel(actor)

    def configure_channel(self, actor, token, proxy_url=None):
        actor.require(CHANNELS)
        if self.native():
            raise DomainError("conflict", "Use the managed Platform bot reference")
        if not TOKEN.fullmatch(token):
            raise DomainError("invalid_input", "Invalid Telegram bot token format")
        if proxy_url:
            try:
                proxy_endpoint(proxy_url)
            except ValueError:
                raise DomainError(
                    "invalid_input",
                    "Use an HTTP CONNECT proxy URL with an explicit port",
                ) from None
        try:
            info = self.bot.identity(token, proxy_url)
        except TelegramError as exc:
            if exc.code == "invalid-token":
                raise DomainError(
                    "invalid_input", "Telegram rejected the bot token"
                ) from None
            raise DomainError(
                "upstream_unavailable", "Could not verify the Telegram bot"
            ) from None
        if (
            not isinstance(info, dict)
            or info.get("is_bot") is not True
            or str(info.get("id")) != token.partition(":")[0]
            or not BOT_NAME.fullmatch(info.get("username") or "")
        ):
            raise DomainError(
                "invalid_input", "Telegram did not return a valid bot identity"
            )
        self.repository.save_telegram(
            str(info["id"]),
            info["username"],
            self.store.encrypt({"token": token, "proxyUrl": proxy_url}),
        )
        return self.channel(actor)

    def disable_channel(self, actor):
        actor.require(CHANNELS)
        current = self.channel(actor)
        self.set_channel_enabled(actor, False, current['revision'])

    def chat(self, actor):
        user = self.account(actor)
        native = self.native()
        if native:
            from .personal_notifications import settings
            return settings(self.repository, native, user)
        row = self.repository.telegram()
        active = bool(row and row["enabled"])
        return {
            "available": active,
            "botUsername": row["username"] if active else None,
            "connected": active
            and self.repository.telegram_chat(user, row["bot_id"]) is not None,
        }

    def link(self, actor):
        user = self.account(actor)
        native = self.native()
        if native:
            from .personal_notifications import binding, live, remember_bot
            from .monitoring_tokens import reveal_token
            if not live(native):
                raise DomainError("conflict", "Platform bot is paused or unavailable")
            token = reveal_token(self.store, native)
            try:
                info = self.bot.identity(token)
            except TelegramError:
                raise DomainError("upstream_unavailable", "Bot identity unavailable") from None
            if (not isinstance(info, dict) or info.get("is_bot") is not True
                    or str(info.get("id")) != token.partition(":")[0]
                    or not isinstance(info.get("username"), str) or not BOT_NAME.fullmatch(info["username"])):
                raise DomainError("upstream_unavailable", "Bot identity unavailable")
            if self.native() != native:
                raise DomainError("conflict", "Bot settings changed")
            row = {"bot_id": binding(native), "username": info["username"]}
            remember_bot(self.repository, row["bot_id"], row["username"])
        else:
            row = self.repository.telegram()
            if row is None or not row["enabled"]:
                raise DomainError("unavailable", "Telegram alerts are not configured")
        raw = secrets.token_urlsafe(24)
        expires = time.time() + 600
        self.repository.new_link(user, row["bot_id"], token_hash(raw), expires)
        return {
            "url": f"https://t.me/{quote(row['username'], safe='')}?start={raw}",
            "expiresAt": expires,
        }

    def unlink(self, actor):
        self.repository.unlink(self.account(actor))
