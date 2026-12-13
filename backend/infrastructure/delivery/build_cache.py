"""Local Docker cache ownership. Registry artifacts remain immutable by digest."""

import hashlib
import logging
import re
import subprocess
from uuid import uuid4

from platform_backend.common.errors import DomainError

logger = logging.getLogger(__name__)
PIN = re.compile(r"[0-9]{20}-[0-9a-f]{64}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
COMPONENT = re.compile(r"[a-z][a-z0-9_-]{0,62}")


class BuildCache:
    def __init__(self, env, registry, project, operation, architecture, *, push_registry=None):
        app, build = operation["applicationId"], operation["id"]
        if not (project and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,89}", app)
                and re.fullmatch(r"build_[a-f0-9]{32}", build)):
            raise DomainError("invalid_input", "Invalid build identity")
        self.env = env
        self.scope = (project, app, architecture, registry)
        self.registry = registry
        self.repository = f"{push_registry or registry}/{app}"
        self.attempt = build + "-" + uuid4().hex
        self.staged = {}
        self.published = {}
        self.previous = {}
        self.resume_release = None

    def _namespace(self, component):
        key = "\0".join((*self.scope, component))
        return "platform-build-cache/" + hashlib.sha256(key.encode()).hexdigest()

    def _docker(self, *args):
        return subprocess.check_output(
            ["docker", "image", *args], env=self.env, text=True,
            stderr=subprocess.DEVNULL, timeout=30,
        ).strip()

    def _pins(self, component):
        name = self._namespace(component)
        tags = self._docker("ls", "--filter", "reference=" + name + ":*", "--format", "{{.Repository}}:{{.Tag}}")
        pins = set()
        for line in tags.splitlines():
            repo, _, tag = line.rpartition(":")
            if repo == name and PIN.fullmatch(tag):
                pins.add(tag)
        return sorted(pins, reverse=True)

    def resume(self, release):
        self.resume_release = release

    def restore(self, generation, release):
        """Recover from committed manifests, even after losing local BuildKit state."""
        _, application, arch, _ = self.scope
        if not release or release["applicationId"] != application:
            return
        for key, component in release["manifest"]["components"].items():
            image = component["image"]
            digest = image["reference"].rpartition("@")[2]
            if not (COMPONENT.fullmatch(key) and image["architecture"] == arch
                    and DIGEST.fullmatch(digest)
                    and image["reference"] == f"{self.registry}/{application}/{key}@{digest}"):
                continue
            self.previous[key] = digest
            attempt = release["toolchain"].get("cacheAttempt", "")
            if not re.fullmatch(r"build_[a-f0-9]{32}-[a-f0-9]{32}", attempt):
                continue
            if not attempt.startswith(release["buildId"] + "-"):
                continue
            # A crash can leave the pushed tag in place before cache promotion.
            # Only reconcile the exact, successful attempt and verified manifest.
            try:
                repo = f"{self.repository}/{key}"
                tag = repo + ":" + attempt
                pin = self._pin(generation, digest)
                pins = self._pins(key)
                image_id = self._docker("inspect", "--format", "{{.Id}}", repo + "@" + digest)
                if not DIGEST.fullmatch(image_id):
                    continue
                if pin in pins:
                    # Promotion can be interrupted between tagging, retiring the
                    # previous pin and cleaning the successful staging tag.
                    pinned = self._namespace(key) + ":" + pin
                    if self._docker("inspect", "--format", "{{.Id}}", pinned) != image_id:
                        continue
                    self._retire_older(key, pin, pins)
                if self._docker("inspect", "--format", "{{.Id}}", tag) != image_id:
                    continue
                if pin not in pins:
                    self._promote(key, generation, image_id, digest)
                self._docker("rm", tag)
            except (OSError, ValueError, subprocess.SubprocessError):
                logger.info("Using registry cache for %s", key)

    def plan(self, component):
        if not COMPONENT.fullmatch(component) or component in self.staged:
            raise DomainError("invalid_input", "Invalid or duplicate build component")
        repository = f"{self.repository}/{component}"
        tag = f"{repository}:{self.attempt}"
        self.staged[component] = tag
        args = ["docker", "build", "--build-arg", "BUILDKIT_INLINE_CACHE=1", "--tag", tag]
        if component in self.previous:
            # Trust the last committed release, never the contents of a mutable tag.
            args.extend(["--cache-from", repository + "@" + self.previous[component]])
        return args

    def published_image(self, component, image_id, digest):
        if component not in self.staged or not DIGEST.fullmatch(image_id) or not DIGEST.fullmatch(digest):
            raise DomainError("upstream_unavailable", "Unexpected published image identity")
        self.published[component] = (image_id, digest)

    @staticmethod
    def _pin(generation, digest):
        return f"{generation:020d}-" + digest.split(":")[1]

    def _promote(self, component, sequence, image_id, digest):
        name = self._namespace(component)
        generation = self._pin(sequence, digest)
        pin = name + ":" + generation
        self._docker("tag", image_id, pin)
        if self._docker("inspect", "--format", "{{.Id}}", pin) != image_id:
            raise ValueError("Cache pin did not resolve to the published image")
        # No shared mutable 'latest' tag. Concurrent finishers can only retire
        # older generations, never a newer winner or another attempt's staging tag.
        self._retire_older(component, generation, self._pins(component))

    def _retire_older(self, component, generation, pins):
        if generation not in pins:
            return
        for older in pins[1:]:
            self._docker("rm", self._namespace(component) + ":" + older)

    def close(self, generation=None):
        """Best effort, after commit or abort. Never delete by image ID or prune the daemon."""
        if generation is not None and self.resume_release:
            self.restore(generation, self.resume_release)
        for component, tag in self.staged.items():
            try:
                if generation is not None and self.published.keys() == self.staged.keys():
                    self._promote(component, generation, *self.published[component])
            except (OSError, ValueError, subprocess.SubprocessError):
                logger.warning("Could not rotate local build cache for %s", component)
                continue
            try:
                self._docker("rm", tag)
            except (OSError, subprocess.SubprocessError):
                logger.warning("Could not remove temporary build tag for %s", component)
