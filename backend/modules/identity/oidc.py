"""First-party application login through the Platform browser session."""

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from functools import cached_property
from urllib.parse import urlencode, urlsplit

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import (
    Boolean,
    Column,
    Float,
    ForeignKey,
    String,
    Table,
    delete,
    insert,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import metadata

from .sessions import check_session
from .passwords import token_hash
from .repository import sessions

FLOW = "/api/v1/oidc"
CLIENTS = FLOW + "/clients"
CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
GRANT = re.compile(r"[A-Za-z0-9_-]{43}")
scopes = frozenset(("openid", "profile"))

clients = Table(
    "identity_oidc_clients",
    metadata,
    Column("id", String, primary_key=True),
    Column("secret_hash", String, nullable=False),
    Column("redirect_uri", String, nullable=False),
    Column("admins_only", Boolean, nullable=False),
    Column("enabled", Boolean, nullable=False),
)
codes = Table(
    "identity_oidc_codes",
    metadata,
    Column("hash", String, primary_key=True),
    Column("client_id", ForeignKey(clients.c.id), nullable=False),
    Column("session_id", ForeignKey(sessions.c.id, ondelete="CASCADE"), nullable=False),
    Column("challenge", String, nullable=False),
    Column("scope", String, nullable=False),
    Column("nonce", String),
    Column("expires_at", Float, nullable=False, index=True),
)
tokens = Table(
    "identity_oidc_tokens",
    metadata,
    Column("hash", String, primary_key=True),
    Column("client_id", ForeignKey(clients.c.id), nullable=False),
    Column("session_id", ForeignKey(sessions.c.id, ondelete="CASCADE"), nullable=False),
    Column("expires_at", Float, nullable=False, index=True),
)
keys = Table(
    "identity_oidc_keys",
    metadata,
    Column("id", String, primary_key=True),
    Column("credential", String, nullable=False),
)
TABLES = (clients, codes, tokens, keys)


class OAuthError(Exception):
    def __init__(self, code, status=400):
        self.code = code
        self.status = status


def validate_redirect(value):
    if (
        not value.isascii()
        or len(value) > 2048
        or any(c.isspace() or ord(c) < 32 for c in value)
        or "\\" in value
    ):
        raise ValueError("Expected a registered HTTPS callback")
    parsed = urlsplit(value)
    port = parsed.port
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.fragment
        or not parsed.path
    ):
        raise ValueError("Expected an HTTPS callback with a path and no fragment")
    if port == 0:
        raise ValueError("Invalid callback port")
    return value


def redirect_uri(uri, **fields):
    return (
        uri
        + (
            "&"
            if "?" in uri and not uri.endswith("?")
            else ""
            if uri.endswith("?")
            else "?"
        )
        + urlencode(fields)
    )


def profile(actor, user):
    return {
        "sub": user["id"],
        "name": user["name"],
        **({"preferred_username": user["login"]} if user["login"] else {}),
        "platformRole": "administrator" if actor.admin else "member",
    }


class ApplicationOIDC:
    def __init__(self, store, identity, secret_service, public_url):
        self.engine = store.engine
        self.store = store
        self.identity = identity
        self.secret_service = secret_service
        self.issuer = public_url + FLOW

    def discovery(self):
        return {
            "issuer": self.issuer,
            "authorization_endpoint": self.issuer + "/authorize",
            "token_endpoint": self.issuer + "/token",
            "userinfo_endpoint": self.issuer + "/userinfo",
            "jwks_uri": self.issuer + "/jwks",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code"],
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": ["RS256"],
            "scopes_supported": sorted(scopes),
            "claims_supported": [
                "iss",
                "sub",
                "aud",
                "exp",
                "iat",
                "nonce",
                "name",
                "preferred_username",
                "platformRole",
            ],
            "token_endpoint_auth_methods_supported": [
                "client_secret_basic",
                "client_secret_post",
            ],
            "code_challenge_methods_supported": ["S256"],
        }

    @cached_property
    def signing_key(self):
        statement = select(keys.c.credential).where(keys.c.id == "active")
        with self.engine.connect() as conn:
            encoded = conn.scalar(statement)
        if encoded is None:
            private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            data = private.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode()
            values = self.store.encrypt({"pem": data, "kid": secrets.token_hex(16)})
            insert_key = (
                sqlite_insert if self.engine.dialect.name == "sqlite" else pg_insert
            )
            with self.engine.begin() as conn:
                conn.execute(
                    insert_key(keys)
                    .values(id="active", credential=values)
                    .on_conflict_do_nothing()
                )
                encoded = conn.scalar(statement)
        bundle = self.store.decrypt(encoded)
        return bundle["kid"], serialization.load_pem_private_key(
            bundle["pem"].encode(), password=None
        )

    def jwks(self):
        kid, private = self.signing_key
        key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
        return {"keys": [{**key, "kid": kid, "alg": "RS256", "use": "sig"}]}

    def register(self, principal, client_id, uri, admins_only):
        validate_redirect(uri)
        shared_secret = secrets.token_urlsafe(32)
        row = {
            "id": client_id,
            "redirect_uri": uri,
            "admins_only": admins_only,
            "enabled": True,
        }
        with self.engine.begin() as conn:
            try:
                conn.execute(
                    insert(clients).values(**row, secret_hash=token_hash(shared_secret))
                )
            except IntegrityError:
                raise DomainError("conflict", "OAuth client already exists") from None
            saved = self.secret_service.create(
                principal,
                f"OIDC · {client_id}",
                "Секрет OIDC-клиента. Используйте его как client_secret приложения.",
                [],
                shared_secret,
                connection=conn,
            )
        return {**row, "client_secret": shared_secret, "secret_id": saved.id}

    def list(self):
        with self.engine.connect() as conn:
            query = select(
                clients.c.id,
                clients.c.redirect_uri,
                clients.c.admins_only,
                clients.c.enabled,
            )
            return [
                dict(row)
                for row in conn.execute(query.order_by(clients.c.id)).mappings()
            ]

    def disable(self, client_id):
        with self.engine.begin() as conn:
            if not conn.execute(
                update(clients).where(clients.c.id == client_id).values(enabled=False)
            ).rowcount:
                raise DomainError("not_found", "OAuth client not found")

    def client(self, client_id):
        with self.engine.connect() as conn:
            return (
                conn.execute(
                    select(clients).where(
                        clients.c.id == client_id, clients.c.enabled.is_(True)
                    )
                )
                .mappings()
                .one_or_none()
            )

    def validate_request(self, query):
        client = self.client(query.get("client_id", ""))
        requested = set(query.get("scope", "profile").split())
        if (
            not client
            or query.get("redirect_uri") != client["redirect_uri"]
            or query.get("response_type") != "code"
            or query.get("code_challenge_method") != "S256"
            or not CHALLENGE.fullmatch(query.get("code_challenge", ""))
            or not 1 <= len(query.get("state", "")) <= 512
            or not requested
            or not requested <= scopes
            or len(query.get("nonce", "")) > 512
        ):
            raise OAuthError("invalid_request")
        return client, " ".join(sorted(requested))

    def authorize(self, cookie, query, client, scope):
        actor = self.identity.sessions.authenticate(cookie)
        if client["admins_only"] and not actor.admin:
            return redirect_uri(
                client["redirect_uri"], error="access_denied", state=query["state"]
            )
        code = secrets.token_urlsafe(32)
        now = time.time()
        with self.engine.begin() as conn:
            conn.execute(delete(codes).where(codes.c.expires_at <= now))
            conn.execute(
                insert(codes).values(
                    hash=token_hash(code),
                    client_id=client["id"],
                    session_id=actor.session_id,
                    challenge=query["code_challenge"],
                    scope=scope,
                    nonce=query.get("nonce"),
                    expires_at=now + 60,
                )
            )
        return redirect_uri(client["redirect_uri"], code=code, state=query["state"])

    def exchange(self, client_id, secret, form):
        client = self.client(client_id)
        if (
            not client
            or not secret
            or not hmac.compare_digest(client["secret_hash"], token_hash(secret))
        ):
            raise OAuthError("invalid_client", 401)
        code, verifier = form.get("code", ""), form.get("code_verifier", "")
        if form.get("grant_type") != "authorization_code":
            raise OAuthError("unsupported_grant_type")
        if (
            form.get("redirect_uri") != client["redirect_uri"]
            or not GRANT.fullmatch(code)
            or not VERIFIER.fullmatch(verifier)
        ):
            raise OAuthError("invalid_grant")
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        now = int(time.time())
        with self.engine.begin() as conn:
            grant = (
                conn.execute(
                    delete(codes)
                    .where(
                        codes.c.hash == token_hash(code),
                        codes.c.client_id == client_id,
                        codes.c.challenge == challenge,
                        codes.c.expires_at > now,
                    )
                    .returning(codes.c.session_id, codes.c.scope, codes.c.nonce)
                )
                .mappings()
                .one_or_none()
            )
        if grant is None:
            raise OAuthError("invalid_grant")
        try:
            actor, user, session_expiry = check_session(
                self.identity, grant["session_id"]
            )
        except DomainError:
            raise OAuthError("invalid_grant") from None
        if client["admins_only"] and not actor.admin:
            raise OAuthError("invalid_grant")
        expires = min(int(session_expiry), now + 8 * 3600)
        raw = secrets.token_urlsafe(32)
        with self.engine.begin() as conn:
            conn.execute(delete(tokens).where(tokens.c.expires_at <= now))
            conn.execute(
                insert(tokens).values(
                    hash=token_hash(raw),
                    client_id=client_id,
                    session_id=actor.session_id,
                    expires_at=expires,
                )
            )
        result = {
            "access_token": raw,
            "token_type": "Bearer",
            "expires_in": expires - now,
            "scope": grant["scope"],
        }
        if "openid" in grant["scope"].split():
            kid, private = self.signing_key
            claims = {
                **profile(actor, user),
                "iss": self.issuer,
                "aud": client_id,
                "iat": now,
                "exp": min(now + 300, expires),
            }
            if grant["nonce"]:
                claims["nonce"] = grant["nonce"]
            result["id_token"] = jwt.encode(
                claims, private, algorithm="RS256", headers={"kid": kid}
            )
        return result

    def userinfo(self, authorization):
        token = authorization.removeprefix("Bearer ")
        if token == authorization or not GRANT.fullmatch(token):
            raise OAuthError("invalid_token", 401)
        with self.engine.connect() as conn:
            grant = (
                conn.execute(
                    select(tokens.c.session_id, clients.c.admins_only)
                    .join(clients, clients.c.id == tokens.c.client_id)
                    .where(
                        tokens.c.hash == token_hash(token),
                        tokens.c.expires_at > time.time(),
                        clients.c.enabled.is_(True),
                    )
                )
                .mappings()
                .one_or_none()
            )
        if grant is None:
            raise OAuthError("invalid_token", 401)
        try:
            actor, user, _ = check_session(self.identity, grant["session_id"])
        except DomainError:
            raise OAuthError("invalid_token", 401) from None
        if grant["admins_only"] and not actor.admin:
            raise OAuthError("invalid_token", 401)
        return profile(actor, user)
