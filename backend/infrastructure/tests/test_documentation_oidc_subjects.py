"""Real signature checks for GitHub's immutable documentation subjects."""
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.github_oidc import GitHubActionsIdentity, ISSUER


@pytest.fixture
def identity():
    source = SimpleNamespace(repositoryName="example/platform", githubRepositoryId="42")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    public.update(kid="test-key", use="sig")
    verifier = GitHubActionsIdentity("https://platform.example", lambda: {"keys": [public]})
    now = int(time.time())
    claims = dict(iss=ISSUER, aud=verifier.audience, iat=now, nbf=now, exp=now + 300,
                  repository=source.repositoryName, repository_id="42", repository_owner_id="123",
                  sub="repo:example@123/platform@42:ref:refs/heads/main", ref="refs/heads/main",
                  sha="a" * 40, event_name="push",
                  workflow_ref="example/platform/.github/workflows/platform-docs.yml@refs/heads/main")
    return source, key, verifier, claims


def verify(identity, updates=None, remove=()):
    source, key, verifier, initial = identity
    claims = {**initial, **(updates or {})}
    for key_to_remove in remove:
        claims.pop(key_to_remove)
    token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test-key"})
    return verifier.verify("Bearer " + token, source)


def test_immutable_subject_roundtrip(identity):
    assert verify(identity)["repository_id"] == "42"


def test_legacy_subject_remains_supported(identity):
    claims = verify(identity, {"sub": "repo:example/platform:ref:refs/heads/main"},
                    remove=("repository_owner_id",))
    assert claims["repository_id"] == "42"


@pytest.mark.parametrize("updates", [
    {"sub": "repo:example@999/platform@42:ref:refs/heads/main"},
    {"sub": "repo:example@123/platform@43:ref:refs/heads/main"},
    {"sub": "repo:attacker@123/platform@42:ref:refs/heads/main"},
    {"sub": "repo:example@123/other@42:ref:refs/heads/main"},
    {"repository_owner_id": "999"},
    {"repository_owner_id": "not-numeric"},
    {"repository_id": "43"},
    {"repository": "attacker/platform"},
    {"ref": "refs/heads/dev"},
    {"sub": "repo:example@123/platform@42:ref:refs/heads/dev"},
    {"event_name": "pull_request"},
    {"workflow_ref": "example/platform/.github/workflows/other.yml@refs/heads/main"},
    {"aud": "https://attacker.example"},
    {"iss": "https://attacker.example"},
    {"sha": "not-a-commit"},
    {"exp": 1},
    {"exp": int(time.time()) + 3600},
])
def test_immutable_identity_is_not_broadened(identity, updates):
    with pytest.raises(DomainError):
        verify(identity, updates)


def test_immutable_subject_requires_signed_owner_id(identity):
    with pytest.raises(DomainError):
        verify(identity, remove=("repository_owner_id",))


def test_unknown_signing_key_rejected(identity):
    source, _, verifier, claims = identity
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = jwt.encode(claims, other, algorithm="RS256", headers={"kid": "test-key"})
    with pytest.raises(DomainError):
        verifier.verify("Bearer " + token, source)
