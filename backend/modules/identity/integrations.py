"""Verified Telegram linking and configurable SMTP invitation delivery."""

import hashlib
import hmac
import smtplib
import ssl
import time
from email.message import EmailMessage
from typing import Protocol
from platform_backend.common.errors import DomainError


class InvitationDelivery(Protocol):
    def send(self, email: str, url: str) -> None: ...


class SMTPDelivery:
    def __init__(self, settings):
        self.settings = settings

    def send(self, email, url):
        s = self.settings
        if not s.smtp_host or not s.smtp_sender:
            raise DomainError(
                "unavailable", "SMTP delivery is not configured; use invitation links"
            )
        message = EmailMessage()
        message["From"], message["To"], message["Subject"] = (
            s.smtp_sender,
            email,
            "Platform invitation",
        )
        message.set_content("Complete your Platform account setup:\n\n" + url + "\n")
        try:
            with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15) as smtp:
                if s.smtp_starttls:
                    smtp.starttls(context=ssl.create_default_context())
                if s.smtp_user:
                    smtp.login(s.smtp_user, s.smtp_password or "")
                smtp.send_message(message)
        except (OSError, smtplib.SMTPException):
            raise DomainError(
                "upstream_unavailable",
                "Invitation delivery failed; revoke and issue a new invitation",
            ) from None


def verify_telegram(data, bot_token, now=None):
    if not bot_token:
        raise DomainError("unavailable", "Telegram bot is not configured")
    fields = {
        key: str(value)
        for key, value in data.items()
        if value is not None and key != "hash"
    }
    try:
        age = (now or time.time()) - int(fields["auth_date"])
        if not 0 <= age <= 300 or not fields["id"].isdigit() or int(fields["id"]) <= 0:
            raise ValueError()
        check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
        signature = hmac.new(
            hashlib.sha256(bot_token.encode()).digest(), check.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(signature, data["hash"]):
            raise ValueError()
    except (KeyError, ValueError, TypeError):
        raise DomainError(
            "invalid_input", "Invalid or expired Telegram authorization"
        ) from None
    return fields
