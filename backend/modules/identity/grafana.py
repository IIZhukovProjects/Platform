"""First-party Grafana OAuth client backed by the Platform browser session."""

import base64
import hashlib
import hmac
import re
import secrets
import time
from urllib.parse import urlencode

from sqlalchemy import Column, Float, ForeignKey, String, Table, delete, insert
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import metadata

from .access import principal_for
from .passwords import token_hash
from .repository import sessions

CLIENT_ID = "platform-grafana"
FLOW = "/api/v1/grafana/oauth"
CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
GRANT = re.compile(r"[a-zA-Z0-9_-]{43}")
ACCESS = re.compile(r"gf1\.(session_[a-f0-9]{32})\.([0-9]{1,12})\.([a-f0-9]{64})")
ACCESS_SECONDS = 8 * 60 * 60

codes = Table(
    "identity_grafana_codes", metadata,
    Column("hash", String, primary_key=True),
    Column("session_id", ForeignKey(sessions.c.id), nullable=False),
    Column("challenge", String, nullable=False),
    Column("expires_at", Float, nullable=False, index=True),
)


def derive(secret, purpose):
    return hmac.digest(secret.encode(), ("grafana-oauth-v1:" + purpose).encode(), "sha256")


def check_session(identity, session_id):
    row = identity.repository.one("sessions", id=session_id)
    now = time.time()
    if (
        not row or row["revoked"] or row["expires_at"] <= now
        or row["last_seen_at"] + identity.sessions.settings.session_idle_seconds <= now
    ):
        raise DomainError("unauthenticated", "Platform session expired")
    user = identity.repository.one("users", id=row["user_id"])
    if not user or user["status"] != "active":
        raise DomainError("unauthenticated", "Platform session expired")
    return principal_for(identity.repository, user, row), user, row["expires_at"]


class GrafanaOAuth:
    def __init__(self, identity, grafana_url, installation_key):
        self.identity = identity
        self.redirect_uri = grafana_url + "/login/generic_oauth"
        self.client_secret = derive(installation_key, "client").hex()
        self.token_key = derive(installation_key, "access")
        self.engine = identity.repository.engine

    def validate_authorization(self, query):
        if (
            query.get("client_id") != CLIENT_ID
            or query.get("response_type") != "code"
            or query.get("redirect_uri") != self.redirect_uri
            or query.get("code_challenge_method") != "S256"
            or not CHALLENGE.fullmatch(query.get("code_challenge", ""))
            or not 16 <= len(query.get("state", "")) <= 512
        ):
            raise DomainError("invalid_input", "Invalid Grafana authorization request")
        return {
            key: query[key] for key in (
                "client_id", "response_type", "redirect_uri",
                "code_challenge_method", "code_challenge", "state"
            )
        }

    def authorize(self, actor, query):
        code = secrets.token_urlsafe(32)
        now = time.time()
        with self.engine.begin() as connection:
            connection.execute(delete(codes).where(codes.c.expires_at < now))
            connection.execute(insert(codes).values(
                hash=token_hash(code), challenge=query["code_challenge"],
                session_id=actor.session_id, expires_at=now + 60,
            ))
        return self.redirect_uri + "?" + urlencode({"code": code, "state": query["state"]})

    def exchange(self, client, secret, form):
        if (
            client != CLIENT_ID or not secret.isascii()
            or not hmac.compare_digest(secret, self.client_secret)
        ):
            raise DomainError("unauthenticated", "Invalid Grafana OAuth client")
        code, verifier = form.get("code", ""), form.get("code_verifier", "")
        if (
            form.get("grant_type") != "authorization_code"
            or form.get("redirect_uri") != self.redirect_uri
            or not GRANT.fullmatch(code) or not VERIFIER.fullmatch(verifier)
        ):
            raise DomainError("invalid_input", "Invalid authorization code exchange")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        now = time.time()
        with self.engine.begin() as connection:
            session = connection.execute(delete(codes).where(
                codes.c.hash == token_hash(code),
                codes.c.challenge == challenge,
                codes.c.expires_at > now,
            ).returning(codes.c.session_id)).scalar_one_or_none()
        if session is None:
            raise DomainError("unauthenticated", "Invalid or expired authorization code")
        _, _, platform_expiration = check_session(self.identity, session)
        expiry = int(min(platform_expiration, now + ACCESS_SECONDS))
        prefix = f"gf1.{session}.{expiry}"
        return {
            "access_token": prefix + "." + hmac.digest(self.token_key, prefix.encode(), "sha256").hex(),
            "token_type": "Bearer", "expires_in": expiry - int(now),
        }

    def authenticate(self, authorization):
        value = authorization.removeprefix("Bearer ")
        match = ACCESS.fullmatch(value)
        if not authorization.startswith("Bearer ") or not match:
            raise DomainError("unauthenticated", "Grafana OAuth token required")
        session, expiry, signature = match.groups()
        expected = hmac.digest(self.token_key, value.rsplit(".", 1)[0].encode(), "sha256").hex()
        if int(expiry) <= time.time() or not hmac.compare_digest(signature, expected):
            raise DomainError("unauthenticated", "Invalid Grafana OAuth token")
        actor, user, _ = check_session(self.identity, session)
        return actor, user
