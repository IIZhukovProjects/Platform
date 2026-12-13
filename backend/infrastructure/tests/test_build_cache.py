import subprocess
from dataclasses import dataclass, field

import pytest

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.delivery.build_cache import BuildCache


OP = {"id": "build_" + "1" * 32, "applicationId": "app_worker"}
REGISTRY = "registry.internal"
PUSH = "builder.local:5000"


def sha(c):
    return "sha256:" + c * 64


@dataclass
class Docker:
    tags: dict = field(default_factory=dict)
    removed: list = field(default_factory=list)

    def call(self, cmd, *args):
        if cmd == "tag":
            self.tags[args[1]] = args[0]
        elif cmd == "inspect":
            if args[-1] not in self.tags:
                raise subprocess.CalledProcessError(1, ["docker"])
            return self.tags[args[-1]]
        elif cmd == "ls":
            return "\n".join(self.tags)
        else:
            assert cmd == "rm" and len(args) == 1 and not args[0].startswith("sha256:")
            self.removed.append(args[0])
            del self.tags[args[0]]

    def session(self, project="project_a", app="app_worker", arch="amd64"):
        cache = BuildCache({}, REGISTRY, project, {**OP, "applicationId": app}, arch, push_registry=PUSH)
        cache._docker = self.call
        return cache

    def stage(self, cache, key="api", image="1", digest="a"):
        argv = cache.plan(key)
        assert "BUILDKIT_INLINE_CACHE=1" in argv
        tag = cache.staged[key]
        self.tags[tag] = sha(image)
        self.tags[tag.split(":build_")[0] + "@" + sha(digest)] = sha(image)
        cache.published_image(key, sha(image), sha(digest))
        return tag


def release(cache):
    return {
        "applicationId": "app_worker", "buildId": OP["id"],
        "toolchain": {"cacheAttempt": cache.attempt},
        "manifest": {"components": {
            k: {"image": {"architecture": "amd64", "reference": f"{REGISTRY}/app_worker/{k}@{digest}"}}
            for k, (_, digest) in cache.published.items()
        }},
    }


def test_one_pin_per_component_preserves_other_projects_architectures_and_non_cache_tags():
    d = Docker({"someone-else:latest": sha("f")})
    first = d.session()
    for key in ("api", "ui"):
        d.stage(first, key)
    first.close(1)
    old = first._pins("api")[0]
    others = [d.session(project="project_b"), d.session(arch="arm64"), d.session(app="app_two")]
    for other in others:
        d.stage(other)
        other.close(1)
    second = d.session()
    second.restore(1, release(first))
    d.stage(second, image="2", digest="b")
    second.close(2)
    assert second._pins("api") == [second._pin(2, sha("b"))]
    assert first._namespace("api") + ":" + old in d.removed
    assert len(first._pins("ui")) == 1
    assert all(len(other._pins("api")) == 1 for other in others)
    assert "someone-else:latest" in d.tags
    assert all("@" not in tag for tag in d.removed)


def test_failed_attempt_cannot_replace_cache_or_drop_a_retry():
    d = Docker()
    first, failed, retry = d.session(), d.session(), d.session()
    d.stage(first)
    first.close(1)
    d.stage(failed, digest="c")
    retry_tag = d.stage(retry, digest="b")
    failed.close()
    assert retry_tag in d.tags
    assert first._pins("api") == [first._pin(1, sha("a"))]
    retry.close(2)
    assert first._pins("api") == [first._pin(2, sha("b"))]


def test_late_completion_cannot_evict_newer_generation():
    d = Docker()
    a, b = d.session(), d.session()
    d.stage(a)
    d.stage(b, image="2", digest="b")
    b.close(4)
    a.close(3)
    assert b._pins("api") == [b._pin(4, sha("b"))]


@pytest.mark.parametrize("resume", [False, True])
def test_reconcile_after_crash_before_or_after_finish(resume):
    d = Docker()
    orphan = d.session()
    tag = d.stage(orphan)
    next_job = d.session()
    if resume:
        next_job.resume(release(orphan))
        next_job.close(3)
    else:
        next_job.restore(3, release(orphan))
    assert tag not in d.tags and next_job._pins("api") == [next_job._pin(3, sha("a"))]
    cold = Docker().session()
    cold.restore(3, release(orphan))
    assert cold.plan("api")[-2:] == ["--cache-from", PUSH + "/app_worker/api@" + sha("a")]


def test_untrusted_or_mismatched_release_is_not_imported():
    d = Docker()
    prior = d.session()
    d.stage(prior)
    for key, value in (("architecture", "arm64"), ("reference", "other.example/app_worker/api@" + sha("a"))):
        payload = release(prior)
        payload["manifest"]["components"]["api"]["image"][key] = value
        c = d.session()
        c.restore(1, payload)
        assert "--cache-from" not in c.plan("api")
    assert not d.removed


def test_reject_duplicate_and_unscoped_targets():
    cache = Docker().session()
    cache.plan("api")
    for value in ("api", "../a", "foo:payload", "-f"):
        with pytest.raises(DomainError):
            cache.plan(value)


@pytest.mark.parametrize("endpoint", ["", " "])
def test_cache_cannot_fall_back_to_default_engine(endpoint):
    from platform_backend.infrastructure.delivery.runner import DockerRunner

    runner = DockerRunner(None, None, REGISTRY, endpoint)
    with pytest.raises(DomainError):
        runner.build_cache("p", OP)


def test_reconcile_after_tag_before_removing_previous_and_staging():
    d = Docker()
    old, interrupted = d.session(), d.session()
    d.stage(old)
    old.close(1)
    staging = d.stage(interrupted, image="2", digest="b")
    latest = interrupted._pin(2, sha("b"))
    d.tags[interrupted._namespace("api") + ":" + latest] = sha("2")
    job = d.session()
    job.restore(2, release(interrupted))
    assert job._pins("api") == [latest]
    assert staging not in d.tags
    job.restore(2, release(interrupted))
    assert job._pins("api") == [latest] and d.removed.count(staging) == 1


def test_mismatched_pin_does_not_evict_verified_old_image():
    d = Docker()
    old, interrupted = d.session(), d.session()
    d.stage(old)
    old.close(1)
    staging = d.stage(interrupted, image="2", digest="b")
    latest = interrupted._pin(2, sha("b"))
    d.tags[interrupted._namespace("api") + ":" + latest] = sha("f")
    before = d.tags.copy()
    d.session().restore(2, release(interrupted))
    assert d.tags == before and staging in d.tags
