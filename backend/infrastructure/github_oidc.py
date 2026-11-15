"""Fixed-issuer GitHub Actions identity; never trusts token-provided key URLs."""

import threading
import time

import httpx
from platform_backend.infrastructure import traced_http
import jwt
from platform_backend.common.errors import DomainError

ISSUER = "https://token.actions.githubusercontent.com"


class GitHubActionsIdentity:
    def __init__(self, public_url, fetch_keys=None):
        self.audience = public_url.rstrip("/") + "/api/v1/documentation"
        self.fetch_keys = fetch_keys or self._fetch
        self.keys, self.until, self.lock = {}, 0, threading.Lock()

    def _fetch(self):
        with (
            traced_http.Client(timeout=10, trust_env=False, follow_redirects=False) as client,
            client.stream("GET", ISSUER + "/.well-known/jwks") as response,
        ):
            response.raise_for_status()
            content = bytearray()
            for part in response.iter_bytes():
                content.extend(part)
                if len(content) > 128 * 1024:
                    raise ValueError("JWKS too large")
            import json

            return json.loads(content)

    def verify(self, authorization, source):
        try:
            if not authorization.startswith("Bearer "):
                raise ValueError()
            token = authorization[7:]
            if len(token) > 16384:
                raise ValueError()
            header = jwt.get_unverified_header(token)
            if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
                raise ValueError()
            with self.lock:
                if time.time() > self.until:
                    data = self.fetch_keys()
                    self.keys = {
                        v["kid"]: jwt.algorithms.RSAAlgorithm.from_jwk(v)
                        for v in data["keys"][:32]
                        if v.get("kty") == "RSA" and v.get("use", "sig") == "sig"
                    }
                    self.until = time.time() + 300
                key = self.keys.get(header["kid"])
            if key is None:
                raise ValueError()
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self.audience,
                issuer=ISSUER,
                options={
                    "require": [
                        "exp",
                        "iat",
                        "nbf",
                        "iss",
                        "aud",
                        "sub",
                        "repository",
                        "repository_id",
                        "ref",
                        "sha",
                        "event_name",
                        "workflow_ref",
                    ]
                },
                leeway=10,
            )
            import re

            if (
                claims["repository"].lower() != source.repositoryName.lower()
                or str(claims["repository_id"]) != source.githubRepositoryId
                or claims["sub"].lower()
                != "repo:" + source.repositoryName.lower() + ":ref:refs/heads/main"
                or claims["ref"] != "refs/heads/main"
                or claims["event_name"] not in ("push", "workflow_dispatch")
                or claims["workflow_ref"].lower()
                != source.repositoryName.lower()
                + "/.github/workflows/platform-docs.yml@refs/heads/main"
                or claims["exp"] - claims["iat"] > 900
                or not re.fullmatch("[a-f0-9]{40,64}", claims["sha"])
            ):
                raise ValueError()
            claims["repository_id"] = str(claims["repository_id"])
            return claims
        except (
            jwt.PyJWTError,
            httpx.HTTPError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
        ):
            raise DomainError(
                "unauthenticated", "Invalid GitHub Actions identity"
            ) from None
