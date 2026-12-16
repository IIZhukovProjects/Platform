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
from .build_cache import BuildCache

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
            from platform_backend.modules.delivery.step_logs import active_log
            sink = active_log.get()
            if sink:
                sink.secrets.update((token, credentials))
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
        head = run(["git", "rev-parse", "HEAD"], destination, env, "verify source SHA", require_complete_output=True)
        if head != commit:
            raise DomainError("conflict", "Checkout SHA differs from source snapshot")
        shutil.rmtree(destination / ".git")


@trace_call("delivery subprocess", SpanKind.INTERNAL)
def run(argv, cwd, env, label, timeout=300, *, require_complete_output=False):
    import codecs
    import selectors
    import signal
    import time
    from platform_backend.modules.delivery.step_logs import active_log

    checkpoint()
    sink = active_log.get()
    secrets = [value for key, value in env.items()
               if any(word in key.upper() for word in ("TOKEN", "PASSWORD", "SECRET", "CREDENTIAL", "AUTH", "GIT_CONFIG_VALUE"))]
    if sink:
        sink.event("Running " + label)
        sink.secrets.update(secrets)
    process = None
    output = bytearray()
    overflow = False
    try:
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=True)
        deadline = time.monotonic() + timeout
        decoders = {"stdout": codecs.getincrementaldecoder("utf-8")("replace"),
                    "stderr": codecs.getincrementaldecoder("utf-8")("replace")}
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, "stdout")
            selector.register(process.stderr, selectors.EVENT_READ, "stderr")
            while selector.get_map():
                checkpoint()
                if time.monotonic() > deadline:
                    raise subprocess.TimeoutExpired(argv, timeout)
                for key, _ in selector.select(0.2):
                    chunk = os.read(key.fileobj.fileno(), 8192)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        text = decoders[key.data].decode(b"", final=True)
                    else:
                        text = decoders[key.data].decode(chunk)
                        if key.data == "stdout":
                            # Machine-readable exporter/inspect results have their own
                            # explicit cap; the diagnostics stream is drained regardless.
                            remaining = 2 * 1024 * 1024 - len(output)
                            overflow = overflow or len(chunk) > remaining
                            output.extend(chunk[:remaining])
                    if sink and text:
                        sink.write(key.data, text, secrets)
            code = process.wait(timeout=max(0.01, deadline - time.monotonic()))
        if sink:
            sink.exit_code(code)
        if overflow and sink:
            sink.event("Command stdout exceeded the return-value cap; diagnostics were truncated")
        if overflow and require_complete_output:
            raise DomainError("invalid_input", "Build command result exceeds limit")
        if code:
            raise subprocess.CalledProcessError(code, argv)
    except (OSError, subprocess.SubprocessError) as exc:
        if sink:
            sink.event(("Command timed out: " if isinstance(exc, subprocess.TimeoutExpired) else "Command failed: ") + label)
        raise DomainError("unavailable", "Build step failed: " + label) from None
    finally:
        if process is not None:
            # Descendants may retain pipes after the process leader exits.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()
    checkpoint()
    return output.decode("utf-8", "replace").strip()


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

    def build_cache(self, project_id, operation):
        if (
            not all(
                REGISTRY.fullmatch(host) for host in (self.registry, self.push_registry)
            )
            or not self.env["DOCKER_HOST"].strip()
        ):
            raise DomainError(
                "unavailable",
                "Configure the dedicated build engine and internal registry",
            )
        if self.architecture not in {"amd64", "arm64"}:
            raise DomainError("invalid_input", "Unsupported build architecture")
        return BuildCache(self.env, self.registry, project_id, operation, self.architecture,
                          push_registry=self.push_registry)

    def build(self, operation, snapshot, step, *, cache):
        with TemporaryDirectory(prefix="delivery-build-") as directory:
            root = Path(directory).resolve()
            source = root / "source"
            source.mkdir()
            with step("checkout"):
                self.source.checkout(snapshot, source)
            with step("validate-checkout"):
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
                artifact = root / "build-result.json"
                prepare = Path(__file__).with_name("prepare.py")
                run([str(python), "-I", str(prepare), str(source), str(artifact)],
                    root, env, "prepare build contexts", timeout=600)
                if artifact.stat().st_size > 2 * 1024 * 1024:
                    raise DomainError("invalid_input", "Codegen build result exceeds limit")
                build_result = json.loads(artifact.read_text())
                for item in build_result["services"]:
                    key = item["service"]
                    args = cache.plan(key)
                    context = source / ".local" / "build" / key
                    if (not IMAGE_TAG.fullmatch(item["image"]) or not context.is_dir()
                            or context.resolve() != context or Path(item["context"]) != context):
                        raise DomainError("invalid_input", "Invalid build context")
                    with step("build/" + key):
                        run([*args, str(context)], root, env, "build image " + key, timeout=1800)
            images = {}
            with step("publish"):
                for item in build_result["services"]:
                    key = item["service"]
                    repository = f"{self.registry}/{operation['applicationId']}/{key}"
                    tag = cache.staged[key]
                    pushed = run(
                        ["docker", "push", tag], root, env, "push image", timeout=900, require_complete_output=True
                    )
                    digest = re.search(r"\bdigest: (sha256:[0-9a-f]{64})\b", pushed)
                    if not digest:
                        raise DomainError(
                            "upstream_unavailable",
                            "Registry did not return a manifest digest",
                        )
                    image_id, architecture = run(
                        [
                            "docker",
                            "image",
                            "inspect",
                            "--format",
                            "{{.Id}} {{.Architecture}}",
                            tag,
                        ],
                        root,
                        env,
                        "inspect architecture", require_complete_output=True,
                    ).split()
                    if architecture != self.architecture:
                        raise DomainError(
                            "conflict",
                            "Image architecture does not match the build runner",
                        )
                    cache.published_image(key, image_id, digest.group(1))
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
                    [str(python), "-I", str(exporter), str(source), str(inputs), str(artifact)],
                    root,
                    env,
                    "export deployment requirements", require_complete_output=True,
                )
                manifest = Manifest.model_validate_json(result)
            return manifest, {
                "codegenVersion": version,
                "lockDigest": codegen["contentSha256"],
                "wheelSha256": checksum,
                "runnerVersion": "2",
                "cacheAttempt": cache.attempt,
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
            from platform_backend.modules.delivery.step_logs import active_log

            sink = active_log.get()
            if sink:
                sink.event("No scripts/test.py; project tests were not run")
            return
        from uuid import uuid4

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
                p.relative_to(context)
                for p in (context / "source").glob("services/*/requirements.txt")
            )
            requirements = [path for path in requirements if re.fullmatch(r"[a-zA-Z0-9/_.-]+", path.as_posix())]
            command = "".join(" -r " + path.as_posix() for path in requirements)

            # Only ordinary package names, extras, and version constraints are
            # independent of the checkout. Preserve pip's previous working
            # directory and the whole source tree for anything more complex.
            package = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
            version = r"(?:===|==|~=|!=|<=|>=|<|>)\s*[A-Za-z0-9][A-Za-z0-9_.+!*-]*"
            named_requirement = re.compile(
                rf"{package}(?:\s*\[\s*{package}(?:\s*,\s*{package})*\s*\])?"
                rf"(?:\s*{version}(?:\s*,\s*{version})*)?",
                re.ASCII,
            )
            archives = (".whl", ".zip", ".tar", ".gz", ".bz2", ".xz", ".lz", ".lzma", ".tgz", ".tbz", ".txz", ".tlz")

            def independent_requirements(path):
                original = source
                for part in path.parts[1:]:
                    original = original / part
                    if original.is_symlink():
                        return False
                staged = context / path
                if not staged.is_file() or staged.stat().st_size > 256 * 1024:
                    return False
                try:
                    content = staged.read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    return False
                for raw_line in content.splitlines():
                    if raw_line.strip().startswith("#"):
                        continue
                    line = re.split(r"\s+#", raw_line, maxsplit=1)[0].strip()
                    if raw_line.endswith("\\") or (line and (
                        len(line) > 1024 or line.lower().endswith(archives)
                        or not named_requirement.fullmatch(line)
                    )):
                        return False
                return True

            before_install, after_install = "COPY . /test\n", ""
            if (not source.is_symlink() and not wheel.is_symlink()
                    and re.fullmatch(r"[a-zA-Z0-9_.-]+\.whl", wheel.name)
                    and all(independent_requirements(path) for path in requirements)):
                dependencies = context / "dependencies"
                dependencies.mkdir()
                (context / wheel.name).rename(dependencies / wheel.name)
                for path in requirements:
                    destination = dependencies / path
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(context / path, destination)
                before_install = "COPY dependencies/ /test/\n"
                after_install = "COPY source /test/source\n"
            (context / "Dockerfile").write_text(
                "FROM python:3.12-slim\nWORKDIR /test\n"
                f"{before_install}"
                f"RUN python -m pip install --no-cache-dir './{wheel.name}[runtime,test,grpc]'{command}\n"
                f"{after_install}"
                "WORKDIR /test/source\nUSER 10001:10001\n"
            )
            tag = f"platform-tests:{identity}-{uuid4().hex}"
            try:
                run(
                    ["docker", "build", "--tag", tag, "."],
                    context,
                    env,
                    "build test environment",
                    timeout=900,
                )
                cpu_count = run(
                    ["docker", "info", "--format", "{{.NCPU}}"],
                    context,
                    env,
                    "inspect build engine CPU capacity", require_complete_output=True,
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
                try:
                    subprocess.run(
                        ["docker", "image", "rm", tag],
                        cwd=context,
                        env=env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=30,
                        check=False,
                    )
                except (OSError, subprocess.SubprocessError):
                    pass  # Cleanup cannot supersede the test outcome.
