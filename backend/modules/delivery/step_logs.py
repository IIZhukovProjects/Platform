"""Bounded diagnostics, redacted before persistence; never serialize task payloads."""

import base64
import json
import re
import time
from contextvars import ContextVar

from sqlalchemy import (
    Column,
    Float,
    Index,
    Integer,
    String,
    Table,
    Text,
    delete,
    insert,
    select,
    tuple_,
)
from platform_backend.infrastructure.database import metadata
from platform_backend.common.errors import DomainError

active_log = ContextVar("delivery_step_log", default=None)
CAP = 1024 * 1024
LINE_CAP = 8192
logs = Table(
    "delivery_step_logs",
    metadata,
    Column("operation", String, primary_key=True),
    Column("step", String, primary_key=True),
    Column("sequence", Integer, primary_key=True),
    Column("stream", String, nullable=False),
    Column("text", Text, nullable=False),
    Column("created", Float, nullable=False),
)
Index("ix_delivery_step_logs_created", logs.c.created)
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|$))")
CREDENTIAL = re.compile(
    r"(?i)(authorization|cookie|set-cookie|password|passwd|token|secret|api[_-]?key|credential|database_url|dsn)\s*[:=].*"
)
URL = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)[^\s/@]+:[^\s/@]+@[^\s]+")


def redact(text, secrets=()):
    from urllib.parse import quote

    text = ANSI.sub("", text)

    values = {str(v) for v in secrets if v}
    values |= {part for value in list(values) for part in value.splitlines() if part}
    values |= {
        variant
        for value in list(values)
        for variant in (
            base64.b64encode(value.encode()).decode(),
            quote(value, safe=""),
        )
    }
    if values:
        pattern = "|".join(
            re.escape(value) for value in sorted(values, key=len, reverse=True)
        )
        text = re.sub(pattern, lambda _: "[redacted]", text)
    if "PRIVATE KEY" in text:
        return "[private key material suppressed]"
    text = ANSI.sub("", text)
    text = CREDENTIAL.sub(lambda m: m.group(1) + "=[redacted]", text)
    text = URL.sub(lambda m: m.group(1) + "[redacted]", text)
    return "".join(c for c in text if c in "\n\t" or ord(c) >= 32)


class StepLog:
    def __init__(self, context, record):
        self.context, self.record = context, record
        record["log"] = dict(available=True, truncated=False, bytes=0, redacted=True)
        self.size = self.sequence = 0
        self.disabled = False
        self.truncated = False
        self.pending = {}
        self.secrets = set()
        self.suppressed = set()
        self.private_key = False
        self.buffer = []
        self.buffer_bytes = 0
        self.last_flush = time.monotonic()

    def write(self, stream, text, secrets=()):
        self.secrets.update(str(v) for v in secrets if v)
        # Only complete lines cross the redaction boundary. This also handles
        # credentials split over subprocess read chunks.
        text = self.pending.pop(stream, "") + text
        lines = text.split("\n")
        self.pending[stream] = lines.pop()
        for line in lines:
            if stream in self.suppressed:
                self.suppressed.remove(stream)
                continue
            self.line(stream, line + "\n")
        if len(self.pending[stream]) > LINE_CAP:
            self.pending[stream] = ""
            self.suppressed.add(stream)
            self.line(stream, "[oversized line suppressed]\n")
            self.truncated = True

    def line(self, stream, text):
        text = ANSI.sub("", text)
        if self.disabled:
            return
        if "BEGIN " in text and "PRIVATE KEY" in text:
            self.private_key = True
        private = self.private_key
        if "END " in text and "PRIVATE KEY" in text:
            self.private_key = False
        safe = (
            "[private key material suppressed]\n"
            if private
            else redact(text, self.secrets)
        )
        if len(safe) > LINE_CAP:
            safe = "[oversized line suppressed]\n"
            self.truncated = True
        encoded = safe.encode("utf-8")
        if self.size + len(encoded) > CAP or self.sequence >= 4096:
            self.truncated = True
            return
        self.buffer.append(
            dict(
                operation=self.context.operation["id"],
                step=self.record["stepId"],
                sequence=self.sequence,
                stream=stream,
                text=safe,
                created=time.time(),
            )
        )
        self.sequence += 1
        self.size += len(encoded)
        self.buffer_bytes += len(encoded)
        if self.buffer_bytes >= 65536 or time.monotonic() - self.last_flush >= 1:
            self.flush()

    def flush(self):
        if not self.buffer:
            return
        from sqlalchemy.exc import SQLAlchemyError

        batch = self.buffer[:]
        try:
            with self.context.repository.transaction(write=True) as records:
                connection = records.connection
                self.context.check(connection)
                if self.sequence == len(batch):
                    expired = (
                        select(logs.c.operation, logs.c.step, logs.c.sequence)
                        .where(logs.c.created < time.time() - 14 * 86400)
                        .limit(1000)
                    )
                    connection.execute(
                        delete(logs).where(
                            tuple_(logs.c.operation, logs.c.step, logs.c.sequence).in_(
                                expired
                            )
                        )
                    )
                connection.execute(insert(logs), batch)
        except SQLAlchemyError:
            self.record["log"] = dict(
                available=False, truncated=True, bytes=0, redacted=True
            )
            self.disabled = True
            self.buffer.clear()
            self.buffer_bytes = 0
            return
        self.buffer.clear()
        self.buffer_bytes = 0
        self.last_flush = time.monotonic()
        self.record["log"] = dict(
            available=True, truncated=self.truncated, bytes=self.size, redacted=True
        )
        if hasattr(self.context, "persist"):
            try:
                self.context.persist()
            except SQLAlchemyError:
                # The authoritative step completion is persisted by its context.
                # A transient diagnostics-progress write must not undo a workload.
                pass

    def event(self, text):
        self.write("event", text + "\n")

    def exit_code(self, code):
        self.record["exitCode"] = code

    def finish(self):
        for stream, text in self.pending.items():
            if stream not in self.suppressed and text:
                self.line(stream, text)
        self.pending.clear()
        self.flush()
        self.record["log"] = dict(
            available=self.sequence > 0 and not self.disabled,
            truncated=self.truncated or self.disabled,
            bytes=self.size if not self.disabled else 0,
            redacted=True,
        )


def page(engine, operation, step, cursor, limit):
    record = next(
        (s for s in operation.get("steps", []) if s.get("stepId") == step), None
    )
    if record is None:
        # Stable ordinal references allow old entries to explicitly report absence.
        if step.isdecimal() and int(step) < len(operation.get("steps", [])):
            record = operation["steps"][int(step)]
        else:
            raise DomainError("not_found", "Delivery step not found")
    offset, position = 0, 0
    if cursor:
        try:
            decoded = json.loads(
                base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
            )
            if (
                not isinstance(decoded, list)
                or len(decoded) != 4
                or decoded[:2] != [operation["id"], step]
                or any(type(v) is not int or v < 0 for v in decoded[2:])
            ):
                raise ValueError()
            offset, position = decoded[2:]
        except (ValueError, TypeError, IndexError):
            raise DomainError("invalid_input", "Invalid step log cursor") from None
    result = dict(
        stepId=step,
        items=[],
        nextCursor=None,
        hasMore=False,
        truncated=(record.get("log") or {}).get("truncated", False),
        complete=record.get("status") != "running",
    )
    if not record.get("stepId"):
        return dict(result, unavailableReason="not_captured")
    used = 0
    next_offset, next_position = offset, position
    with engine.connect() as connection:
        rows = connection.execute(
            select(logs)
            .where(
                logs.c.operation == operation["id"],
                logs.c.step == step,
                logs.c.sequence >= offset,
            )
            .order_by(logs.c.sequence)
            .limit(4097)
        ).mappings()
        for row in rows:
            if used >= limit:
                result["hasMore"] = True
                break
            text = row["text"][position if row["sequence"] == offset else 0 :]
            # Keep Unicode characters intact; byte limits below a single codepoint
            # cannot carry it. Report invalid input instead of looping forever.
            piece = text.encode()[: limit - used].decode("utf-8", "ignore")
            if text and not piece:
                if result["items"]:
                    result["hasMore"] = True
                    break
                raise DomainError(
                    "invalid_input",
                    "Log limit is smaller than the next UTF-8 character",
                )
            # A bounded page may split one stored line. Give each fragment a
            # stable increasing ID so clients can deduplicate without losing it.
            fragment = position if row["sequence"] == offset else 0
            result["items"].append(
                dict(
                    sequence=row["sequence"] * (LINE_CAP + 1) + fragment,
                    stream=row["stream"],
                    text=piece,
                )
            )
            used += len(piece.encode())
            if len(piece) < len(text):
                next_offset = row["sequence"]
                next_position = (position if row["sequence"] == offset else 0) + len(
                    piece
                )
                result["hasMore"] = True
                break
            next_offset, next_position = row["sequence"] + 1, 0
    if result["items"]:
        result["nextCursor"] = (
            base64.urlsafe_b64encode(
                json.dumps([operation["id"], step, next_offset, next_position]).encode()
            )
            .decode()
            .rstrip("=")
        )
    if (
        offset == 0
        and not result["items"]
        and record.get("status") != "running"
        and (record.get("log") or {}).get("bytes", 0)
    ):
        result["unavailableReason"] = "expired"
    return result
