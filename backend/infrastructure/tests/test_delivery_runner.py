import re
import subprocess
from types import SimpleNamespace

import pytest

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.delivery import runner


@pytest.fixture
def test_image(tmp_path, monkeypatch):
    source = tmp_path / "checkout"
    (source / "scripts").mkdir(parents=True)
    (source / "scripts/test.py").write_text("print('test')\n")
    wheel = tmp_path / "platform_codegen-1.0.0-py3-none-any.whl"
    wheel.write_bytes(b"verified wheel fixture")
    state = SimpleNamespace(source=source, wheel=wheel, builds=[], calls=[], cleanup=[], fail=None,
                            cleanup_timeout=False)

    def run(argv, cwd, env, label, timeout=300, *, require_complete_output=False):
        state.calls.append((argv, label, env))
        if label == "build test environment":
            state.builds.append({path.relative_to(cwd).as_posix(): path.read_bytes()
                                 for path in cwd.rglob("*") if path.is_file()})
        if state.fail == label:
            raise DomainError("unavailable", label)
        return "12" if label == "inspect build engine CPU capacity" else ""

    def remove(argv, **kwargs):
        state.cleanup.append(argv)
        if state.cleanup_timeout:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(runner, "run", run)
    monkeypatch.setattr(runner.subprocess, "run", remove)
    build = runner.DockerRunner(None, None, "registry.example", "unix:///unopened.sock")
    state.test = lambda: build.test(source, wheel, {"DOCKER_BUILDKIT": "1"}, "operation_test")
    return state


def requirements(source, name, content):
    path = source / "services" / name / "requirements.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def install_inputs(context):
    layers = context["Dockerfile"].decode().splitlines()
    install = next(index for index, line in enumerate(layers) if line.startswith("RUN python -m pip install"))
    assert layers[:install] == ["FROM python:3.12-slim", "WORKDIR /test", "COPY dependencies/ /test/"]
    inputs = {path.removeprefix("dependencies/"): body for path, body in sorted(context.items())
              if path.startswith("dependencies/")}
    assert layers[install + 1:] == ["COPY source /test/source", "WORKDIR /test/source", "USER 10001:10001"]
    return layers[:install + 1], inputs


def test_index_dependencies_are_cached_across_source_edits(test_image):
    source = test_image.source
    api = requirements(source, "api", "# requirements\nhttpx[http2]>=0.27,<1   # pinned range\n")
    requirements(source, "worker", "zope.interface==7.0.0\n")
    requirements(source, "skip space", "-r whatever.txt\n")
    (source / ".env").write_text("synthetic env")
    (source / ".local").mkdir()
    (source / ".local/generated.py").write_text("unused")
    (source / "main.py").write_text("first")
    test_image.test()
    first = test_image.builds[0]
    command, inputs = install_inputs(first)
    assert list(inputs) == [test_image.wheel.name, "source/services/api/requirements.txt",
                            "source/services/worker/requirements.txt"]
    assert command[-1].endswith(" -r source/services/api/requirements.txt -r source/services/worker/requirements.txt")
    assert all(".env" not in path and ".local" not in path for path in first)

    (source / "main.py").write_text("second")
    test_image.test()
    second = test_image.builds[-1]
    assert first["source/main.py"] != second["source/main.py"]
    assert install_inputs(second) == (command, inputs)

    api.write_text("httpx[http2]==0.28.1\n")
    test_image.test()
    assert install_inputs(test_image.builds[-1]) != (command, inputs)
    previous = install_inputs(test_image.builds[-1])
    test_image.wheel.write_bytes(b"different verified wheel fixture")
    test_image.test()
    assert install_inputs(test_image.builds[-1]) != previous


def test_projects_without_service_requirements_copy_only_the_wheel_before_install(test_image):
    test_image.test()
    command, inputs = install_inputs(test_image.builds[0])
    assert list(inputs) == [test_image.wheel.name]
    assert not command[-1].endswith("requirements.txt")


def test_many_services_still_use_one_dependency_copy_layer(test_image):
    for service in range(130):
        requirements(test_image.source, f"service-{service:03}", "httpx==0.28.1\n")
    test_image.test()
    command, inputs = install_inputs(test_image.builds[0])
    assert len(inputs) == 131
    assert command[-1].count(" -r ") == 130


@pytest.mark.parametrize("entry", [
    "-r nested.txt", "-rnested.txt", "--requirement=nested.txt", "-c nested.txt", "-cnested.txt",
    "--constraint=nested.txt", "./source/package", "source/package", "-e ./source/package",
    "package @ file:./source/package", "package @ https://example.invalid/package.zip",
    "git+https://example.invalid/package.git", "package.whl", "--find-links ./source/vendor",
    "${REQUIREMENT}", "package==1.0 \\\n  --hash=sha256:example",
])
def test_ambiguous_requirements_retain_the_original_context_before_pip(test_image, entry):
    source = test_image.source
    path = requirements(source, "api", entry + "\n")
    (path.parent / "nested.txt").write_text("httpx==0.28.1\n")
    (source / "package").mkdir()
    (source / "package/pyproject.toml").write_text("[project]\nname = 'package'\n")
    test_image.test()
    context = test_image.builds[0]
    dockerfile = context["Dockerfile"].decode()
    assert "COPY . /test\nRUN python -m pip install" in dockerfile
    assert " -r source/services/api/requirements.txt\n" in dockerfile
    assert context["source/services/api/requirements.txt"].decode() == entry + "\n"
    assert "source/services/api/nested.txt" in context and "source/package/pyproject.toml" in context


def test_symlinked_requirements_use_the_existing_fallback(test_image):
    source = test_image.source
    actual = source / "shared.txt"
    actual.write_text("httpx==0.28.1\n")
    dependency = requirements(source, "api", "")
    dependency.unlink()
    dependency.symlink_to(actual)
    test_image.test()
    context = test_image.builds[0]
    assert b"COPY . /test\nRUN python -m pip install" in context["Dockerfile"]
    assert context["source/services/api/requirements.txt"] == actual.read_bytes()


@pytest.mark.parametrize("failed_step", ["build test environment", "run project tests"])
def test_each_attempt_cleans_up_its_own_tag_even_after_failure(test_image, failed_step):
    test_image.fail = failed_step
    test_image.cleanup_timeout = True
    with pytest.raises(DomainError, match=failed_step):
        test_image.test()
    first = test_image.calls[0][0][3]
    assert re.fullmatch(r"platform-tests:operation_test-[a-f0-9]{32}", first)
    assert test_image.cleanup == [["docker", "image", "rm", first]]

    test_image.fail = None
    test_image.cleanup_timeout = False
    test_image.calls.clear()
    test_image.test()
    second = test_image.calls[0][0][3]
    assert second != first and re.fullmatch(r"platform-tests:operation_test-[a-f0-9]{32}", second)
    argv = test_image.calls[-1][0]
    assert argv[-3:] == [second, "python", "scripts/test.py"]
    assert argv[argv.index("--network") + 1] == "none"
    assert argv[argv.index("--cpus") + 1] == "2"
    assert test_image.cleanup[-1] == ["docker", "image", "rm", second]
