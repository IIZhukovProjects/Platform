"""Evaluate PromQL in the project's tenant and deliver authorized notifications."""

import logging
import math
import operator
import re
import time
from urllib.parse import quote
from uuid import uuid4

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.telegram_alerts import TelegramBot, TelegramError
from platform_backend.modules.identity.passwords import token_hash
from platform_backend.modules.identity.repository import IdentityRepository

from .alert_repository import AlertRepository, channel, deliveries, public_rule, rules
from .alerts import RECEIVE, AlertService
from .project_queries import ProjectQueries

logger = logging.getLogger(__name__)
COMPARISONS = {
    "gt": (operator.gt, max),
    "gte": (operator.ge, max),
    "lt": (operator.lt, min),
    "lte": (operator.le, min),
}
START = re.compile(r"/start(?:@[a-zA-Z0-9_]{5,32})? ([a-zA-Z0-9_-]{32})")


def instant_value(response, extreme):
    if response.get("status") != "success":
        raise ValueError("Unexpected Prometheus response")
    data = response["data"]
    if data["resultType"] == "scalar":
        points = [data["result"]]
    elif data["resultType"] == "vector":
        points = [item["value"] for item in data["result"] if "value" in item]
        if not points and data["result"]:
            raise ValueError("A numeric instant vector is required")
    else:
        raise ValueError("A numeric scalar or instant vector is required")
    numbers = [float(point[1]) for point in points]
    return extreme((value for value in numbers if math.isfinite(value)), default=None)


def update_proofs(updates, offset):
    proofs = []
    for update in updates:
        if type(update.get("update_id")) is not int:
            continue
        offset = max(offset, update["update_id"] + 1)
        message = update.get("message", {})
        chat = message.get("chat", {})
        sender = message.get("from", {})
        if (
            chat.get("type") != "private"
            or chat.get("id") != sender.get("id")
            or sender.get("is_bot") is not False
            or type(chat.get("id")) is not int
            or chat["id"] <= 0
        ):
            continue
        match = START.fullmatch(message.get("text") or "")
        if match:
            proofs.append((token_hash(match[1]), str(chat["id"])))
    return offset, proofs


class AlertWorker:
    def __init__(self, store, zones, *, bot=None, queries=None, clock=time.time):
        self.repository = AlertRepository(store.engine)
        self.identity = IdentityRepository(store.engine)
        self.service = AlertService(self.repository, zones, store, bot or TelegramBot())
        self.queries = queries or ProjectQueries(zones)
        self.store, self.clock = store, clock

    def evaluate(self):
        row = self.repository.claim(rules, self.clock(), rules.c.enabled.is_(True))
        if row is None:
            return
        rule = public_rule(row)
        compare, extreme = COMPARISONS[rule.comparison]
        now = self.clock()
        result = {
            "evaluated_at": now,
            "next_at": now + rule.intervalSeconds,
            "value": None,
            "evaluation": "error",
        }
        try:
            zone = self.service.project_zone(rule.projectId)
            if zone:
                response = self.queries.query_zone(
                    zone, rule.projectId, "metrics", {"query": rule.query}
                )
                result["value"] = instant_value(response, extreme)
                result["evaluation"] = (
                    "ok" if result["value"] is not None else "no-data"
                )
        except (DomainError, KeyError, ValueError, TypeError, IndexError):
            pass

        state, pending, cycle = row["state"], row["pending_at"], row["cycle"]
        event = None
        value = result["value"]
        if result["evaluation"] != "ok":
            if state == "pending":
                state, pending = "normal", None
        elif compare(value, rule.threshold):
            if state != "firing":
                if (
                    pending is None
                    or now - row["evaluated_at"] > 2 * rule.intervalSeconds
                ):
                    pending = now
                state = "pending"
                if now - pending >= rule.forSeconds:
                    state, pending, cycle, event = "firing", None, uuid4().hex, "firing"
        else:
            event = "resolved" if state == "firing" else None
            state, pending, cycle = "normal", None, None

        message = ""
        if event:
            project = self.service.zones.projects.one("projects", rule.projectId)
            label = "Алерт сработал" if event == "firing" else "Алерт снят"
            url = f"{self.store.config.public_url}/projects/{quote(rule.projectId, safe='')}/observability"
            message = f"{label}\n{project.name} · {rule.name}\nЗначение {value:g}, порог {rule.threshold:g}\n{url}"
        self.repository.apply_result(
            row,
            {**result, "state": state, "pending_at": pending, "cycle": cycle},
            event,
            message,
            now,
        )

    def poll_bot(self):
        row = self.repository.claim(
            channel, self.clock(), channel.c.enabled.is_(True), duration=30
        )
        if row is None:
            return
        try:
            credential = self.store.decrypt(row["credential"])
            now = self.clock()
            offset = row["offset"] if now - row["last_update_at"] < 86400 else 0
            updates = self.service.bot.updates(
                credential["token"], offset, credential.get("proxyUrl")
            )
            offset, proofs = update_proofs(updates, offset)
            self.repository.record_updates(
                row, offset, proofs, self.clock(), bool(updates)
            )
        except TelegramError as exc:
            self.repository.finish(
                channel,
                row,
                error=exc.code,
                next_at=self.clock() + max(30, exc.retry_after),
            )

    def notify(self):
        row = self.repository.claim(
            deliveries, self.clock(), deliveries.c.status == "queued", duration=30
        )
        if row is None:
            return
        project = self.repository.delivery_context(row)
        try:
            actor = self.identity.principal(row["user_id"]) if project else None
        except DomainError:
            actor = None
        configured = self.repository.telegram()
        chat = None
        if (
            actor
            and actor.allows(RECEIVE, [project])
            and configured
            and configured["enabled"]
        ):
            chat = self.repository.telegram_chat(row["user_id"], configured["bot_id"])
        if not chat or self.clock() - row["created_at"] >= 86400:
            self.repository.finish(deliveries, row, status="skipped")
            return
        if row["event"] == "resolved":
            previous = self.repository.firing_status(row)
            if previous == "queued":
                self.repository.finish(deliveries, row, next_at=self.clock() + 5)
                return
            if previous != "sent":
                self.repository.finish(deliveries, row, status="skipped")
                return
        attempts = row["attempts"] + 1
        try:
            credential = self.store.decrypt(configured["credential"])
            self.service.bot.send(
                credential["token"], chat, row["message"], credential.get("proxyUrl")
            )
        except TelegramError as exc:
            if exc.retryable and attempts < 8:
                delay = max(exc.retry_after, min(3600, 5 * 2**attempts))
                self.repository.finish(
                    deliveries, row, attempts=attempts, next_at=self.clock() + delay
                )
            else:
                self.repository.finish(
                    deliveries, row, attempts=attempts, status="failed"
                )
        else:
            self.repository.finish(deliveries, row, attempts=attempts, status="sent")

    def run(self, stop):
        next_cleanup = next_alerts = 0
        while not stop.is_set():
            from . import personal_notifications as personal

            try:
                config = self.service.native()
            except Exception as exc:
                logger.warning(
                    "Cannot read notification settings: %s", type(exc).__name__
                )
                stop.wait(10)
                continue
            if self.clock() >= next_cleanup:
                try:
                    self.repository.prune(self.clock())
                except Exception as exc:
                    logger.warning("Alert cleanup failed: %s", type(exc).__name__)
                next_cleanup = self.clock() + 3600
            if config:
                if not personal.live(config):
                    stop.wait(10)
                    continue
                # Alertmanager still owns infrastructure alerts. Consume only
                # pending private /start proofs for the managed bot.
                actions = [personal.poll, personal.notify]
                if self.clock() >= next_alerts:
                    actions.append(personal.collect_alerts)
                    next_alerts = self.clock() + 60
                for action in actions:
                    if stop.is_set():
                        return
                    try:
                        action(self, config)
                    except Exception as exc:
                        logger.warning(
                            "Private notification %s failed: %s",
                            action.__name__,
                            type(exc).__name__,
                        )
                stop.wait(5)
                continue
            for step in (self.evaluate, self.poll_bot, self.notify):
                if stop.is_set():
                    return
                try:
                    step()
                except Exception as exc:
                    logger.warning(
                        "Alert worker %s failed: %s", step.__name__, type(exc).__name__
                    )
            stop.wait(1)
