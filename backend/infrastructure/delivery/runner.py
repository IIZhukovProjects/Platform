"""Pinned GitHub checkout and codegen build on a dedicated Docker engine."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from agent.src.infrastructure.tracing import trace_call
from opentelemetry.trace import SpanKind
from platform_backend.infrastructure import traced_http
import yaml
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.execution import checkpoint
from platform_backend.infrastructure.github import normalize_url
from platform_backend.modules.delivery.contracts import Manifest

VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)+(?:[a-z]+[0-9]+|\.dev[0-9]+)?")
SHA = re.compile(r"[0-9a-f]{40}")
REGISTRY = re.compile(r"[a-z0-9.-]+(?::[0-9]{1,5})?(?:/[a-z0-9_-]+)*")
IMAGE_TAG = re.compile(r"[a-z0-9][a-z0-9._-]*:[a-z0-9][a-z0-9._-]*")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


class GitHubSource:
    def __init__(self, provider):
        self.provider = provider

    def resolve(self, repository):
        return self.provider.head(repository)

    def checkout(self, snapshot, destination):
        url = normalize_url(snapshot["url"]) + ".git"
        commit = snapshot["commitSha"]
        if not SHA.fullmatch(commit):
            raise DomainError("invalid_input", "Invalid source commit SHA")
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(destination),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.followRedirects",
            "GIT_CONFIG_VALUE_0": "false",
        }
        token = self.provider.checkout_token(snapshot["url"])
        if token:
            import base64

            credentials = base64.b64encode(
                ("x-access-token:" + token).encode()
            ).decode()
            env.update(
                GIT_CONFIG_COUNT="2",
                GIT_CONFIG_KEY_1="http.https://github.com/.extraheader",
                GIT_CONFIG_VALUE_1="Authorization: Basic " + credentials,
            )
        run(["git", "init", "-q"], destination, env, "initialize checkout")
        run(
            ["git", "fetch", "--depth=1", "--no-tags", url, commit],
            destination,
            env,
            "fetch pinned source",
        )
        run(
            ["git", "-c", "core.hooksPath=/dev/null", "checkout", "--detach", commit],
            destination,
            env,
            "checkout pinned source",
        )
        head = run(["git", "rev-parse", "HEAD"], destination, env, "verify source SHA")
        if head != commit:
            raise DomainError("conflict", "Checkout SHA differs from source snapshot")
        shutil.rmtree(destination / ".git")


@trace_call("delivery subprocess", SpanKind.INTERNAL)
def run(argv, cwd, env, label, timeout=300):
    checkpoint()
    try:
        completed = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            check=True,
            timeout=timeout,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise DomainError("unavailable", "Build step failed: " + label) from None
    checkpoint()
    return completed.stdout.strip()


class CodegenWheel:
    """Release checksum from the configured toolchain source, verified before install."""

    def __init__(self, source, directory=None):
        self.source = source
        self.directory = Path(directory) if directory else None

    def fetch(self, version, directory):
        name = f"platform_codegen-{version}-py3-none-any.whl"
        if self.directory:
            checksum = (self.directory / "SHA256SUMS").read_text()
            wheel = (self.directory / name).read_bytes()
        else:
            base = self.source.rstrip("/") + "/v" + version
            with traced_http.Client(
                follow_redirects=True, timeout=45, trust_env=False
            ) as client:
                checksum = self.download(client, base + "/SHA256SUMS", 65536).decode()
                wheel = self.download(client, base + "/" + name, 32 * 1024 * 1024)
        expected = next(
            (
                row[0]
                for line in checksum.splitlines()
                if len(row := line.split()) == 2 and row[1].lstrip("*") == name
            ),
            "",
        )
        if hashlib.sha256(wheel).hexdigest() != expected:
            raise DomainError("conflict", "Codegen release wheel checksum mismatch")
        path = directory / name
        path.write_bytes(wheel)
        return path, expected

    @staticmethod
    def download(client, url, limit):
        try:
            with client.stream("GET", url) as response:
                response.raise_for_status()
                body = bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) > limit:
                        raise DomainError(
                            "invalid_input", "Toolchain release artifact exceeds limit"
                        )
                return bytes(body)
        except httpx.HTTPError:
            raise DomainError(
                "upstream_unavailable", "Cannot download pinned codegen release"
            ) from None


class DockerRunner:
    def __init__(
        self,
        source,
        wheel,
        registry,
        docker_host,
        *,
        architecture="amd64",
        docker_config=None,
        push_registry=None,
    ):
        self.source, self.wheel, self.registry = source, wheel, registry
        self.architecture = architecture
        self.push_registry = push_registry or registry
        self.env = {
            "PATH": os.environ["PATH"],
            "DOCKER_HOST": docker_host,
            "DOCKER_BUILDKIT": "1",
            "DOCKER_DEFAULT_PLATFORM": f"linux/{architecture}",
        }
        if docker_config:
            self.env["DOCKER_CONFIG"] = docker_config
        for key in ("DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
            if key in os.environ:
                self.env[key] = os.environ[key]

    def build(self, operation, snapshot, step):
        if (
            not all(
                REGISTRY.fullmatch(host) for host in (self.registry, self.push_registry)
            )
            or not self.env["DOCKER_HOST"]
        ):
            raise DomainError(
                "unavailable",
                "Configure the dedicated build engine and internal registry",
            )
        if self.architecture not in {"amd64", "arm64"}:
            raise DomainError("invalid_input", "Unsupported build architecture")
        with TemporaryDirectory(prefix="delivery-build-") as directory:
            root = Path(directory).resolve()
            source = root / "source"
            source.mkdir()
            with step("checkout"):
                self.source.checkout(snapshot, source)
            self.safe_tree(source)
            lock = source / "codegen.lock.yaml"
            with step("toolchain"):
                if not lock.is_file() or lock.stat().st_size > 8192:
                    raise DomainError(
                        "invalid_input", "Missing or oversized codegen lock"
                    )
                codegen = yaml.safe_load(lock.read_text())["codegen"]
                version = codegen["version"]
                if codegen[
                    "distribution"
                ] != "platform-codegen" or not VERSION.fullmatch(version):
                    raise DomainError("invalid_input", "Unsupported codegen lock")
                wheel, checksum = self.wheel.fetch(version, root)
                env = {
                    **self.env,
                    "HOME": str(root),
                    "BUILDX_CONFIG": str(root / "buildx"),
                    "PIP_CONFIG_FILE": "/dev/null",
                    "PYTHONNOUSERSITE": "1",
                }
                run(
                    [sys.executable, "-m", "venv", str(root / "toolchain")],
                    root,
                    env,
                    "create toolchain environment",
                )
                python = root / "toolchain/bin/python"
                run(
                    [str(python), "-m", "pip", "install", str(wheel)],
                    root,
                    env,
                    "install codegen",
                )
                cli = [str(python), "-I", "-m", "platform_codegen"]
                if not re.fullmatch(r"[0-9a-f]{64}", codegen["contentSha256"]):
                    raise DomainError(
                        "invalid_input", "Invalid codegen content fingerprint"
                    )
                if not lock.exists():
                    raise DomainError(
                        "invalid_input", "Source snapshot has no codegen lock"
                    )
                run(
                    [*cli, "lock", "--project", str(source)],
                    root,
                    env,
                    "verify codegen fingerprint",
                )
            with step("validate"):
                run([*cli, "validate", "--project", str(source)], root, env, "validate")
            with step("generate"):
                run(
                    [*cli, "generate", "--mode", "platform", "--project", str(source)],
                    root,
                    env,
                    "generate",
                )
            with step("tests"):
                self.test(source, wheel, env, operation["id"])
            with step("build"):
                run(
                    [*cli, "build", "--project", str(source)],
                    root,
                    env,
                    "build images",
                    timeout=3600,
                )
                artifact = source / ".local/build-result.json"
                if artifact.stat().st_size > 2 * 1024 * 1024:
                    raise DomainError(
                        "invalid_input", "Codegen build result exceeds limit"
                    )
                build_result = json.loads(artifact.read_text())
            images = {}
            with step("publish"):
                for item in build_result["services"]:
                    key, image = item["service"], item["image"]
                    if not re.fullmatch(
                        r"[a-z][a-z0-9_-]{0,62}", key
                    ) or not IMAGE_TAG.fullmatch(image):
                        raise DomainError("invalid_input", "Invalid component image")
                    repository = f"{self.registry}/{operation['applicationId']}/{key}"
                    tag = f"{self.push_registry}/{operation['applicationId']}/{key}:{operation['id']}"
                    run(["docker", "tag", image, tag], root, env, "tag image")
                    pushed = run(
                        ["docker", "push", tag], root, env, "push image", timeout=900
                    )
                    digest = re.search(r"\bdigest: (sha256:[0-9a-f]{64})\b", pushed)
                    if not digest:
                        raise DomainError(
                            "upstream_unavailable",
                            "Registry did not return a manifest digest",
                        )
                    architecture = run(
                        [
                            "docker",
                            "image",
                            "inspect",
                            "--format",
                            "{{.Architecture}}",
                            tag,
                        ],
                        root,
                        env,
                        "inspect architecture",
                    )
                    if architecture != self.architecture:
                        raise DomainError(
                            "conflict",
                            "Image architecture does not match the build runner",
                        )
                    images[key] = {
                        "reference": repository + "@" + digest.group(1),
                        "architecture": architecture,
                    }
            with step("manifest"):
                # -I prevents repository modules from shadowing the runner or codegen.
                exporter = Path(__file__).with_name("export.py")
                inputs = root / "images.json"
                inputs.write_text(json.dumps(images))
                result = run(
                    [str(python), "-I", str(exporter), str(source), str(inputs)],
                    root,
                    env,
                    "export deployment requirements",
                )
                manifest = Manifest.model_validate_json(result)
            return manifest, {
                "codegenVersion": version,
                "lockDigest": codegen["contentSha256"],
                "wheelSha256": checksum,
                "runnerVersion": "1",
            }

    @staticmethod
    def safe_tree(root):
        for entries, path in enumerate(root.rglob("*"), start=1):
            if (
                entries > 25000
                or path.is_symlink()
                or (path.is_file() and path.stat().st_size > 64 * 1024 * 1024)
            ):
                raise DomainError("invalid_input", "Unsafe or oversized build input")
        if (root / ".local").exists():
            raise DomainError(
                "invalid_input", "The .local directory is reserved for the runner"
            )

    def test(self, source, wheel, env, identity):
        if not (source / "scripts/test.py").is_file():
            return
        # Docker sends the context to the dedicated engine. No host bind, Docker socket,
        # API credentials, registry credentials or runtime secrets enter the test container.
        with TemporaryDirectory(prefix="delivery-tests-") as directory:
            context = Path(directory)
            shutil.copytree(
                source,
                context / "source",
                ignore=shutil.ignore_patterns(".local", ".env", "*.env"),
            )
            shutil.copy2(wheel, context)
            requirements = sorted(
                str(p.relative_to(context))
                for p in (context / "source").glob("services/*/requirements.txt")
            )
            command = "".join(
                " -r " + path
                for path in requirements
                if re.fullmatch(r"[a-zA-Z0-9/_.-]+", path)
            )
            (context / "Dockerfile").write_text(
                "FROM python:3.12-slim\nWORKDIR /test\nCOPY . /test\n"
                f"RUN python -m pip install --no-cache-dir './{wheel.name}[runtime,test,grpc]'{command}\n"
                "WORKDIR /test/source\nUSER 10001:10001\n"
            )
            tag = "platform-tests:" + identity
            run(
                ["docker", "build", "--tag", tag, "."],
                context,
                env,
                "build test environment",
                timeout=900,
            )
            try:
                cpu_count = run(
                    ["docker", "info", "--format", "{{.NCPU}}"],
                    context,
                    env,
                    "inspect build engine CPU capacity",
                )
                if not cpu_count.isdecimal() or int(cpu_count) < 1:
                    raise DomainError("unavailable", "Invalid build engine CPU capacity")
                run(
                    [
                        "docker",
                        "run",
                        "--rm",
                        "--network",
                        "none",
                        "--cap-drop",
                        "ALL",
                        "--security-opt",
                        "no-new-privileges",
                        "--pids-limit",
                        "128",
                        "--memory",
                        "1024m",
                        "--cpus",
                        str(min(2, int(cpu_count))),
                        tag,
                        "python",
                        "scripts/test.py",
                    ],
                    context,
                    env,
                    "run project tests",
                    timeout=600,
                )
            finally:
                subprocess.run(
                    ["docker", "image", "rm", tag],
                    cwd=context,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                    check=False,
                )
