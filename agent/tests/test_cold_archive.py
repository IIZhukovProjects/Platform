"""Host-independent adversarial tests of offline volume transfer primitives."""

import hashlib
import io
import os
import tarfile

import pytest
from agent.src.tasks.data.cold_archive import import_volume, require_stopped


def archive(tmp_path, name="data/file", content=b"persistent", kind=tarfile.REGTYPE):
    path = tmp_path / "archive.tar.gz"
    with tarfile.open(path, "w:gz") as output:
        if name.startswith("data/"):
            directory = tarfile.TarInfo("data")
            directory.type = tarfile.DIRTYPE
            directory.mode = 0o700
            directory.uid, directory.gid = os.getuid(), os.getgid()
            output.addfile(directory)
        entry = tarfile.TarInfo(name)
        entry.type = kind
        entry.uid, entry.gid = os.getuid(), os.getgid()
        entry.size = len(content) if kind == tarfile.REGTYPE else 0
        output.addfile(entry, io.BytesIO(content) if entry.size else None)
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def test_import_preserves_contents_and_refuses_overwrite(tmp_path):
    path, digest = archive(tmp_path)
    root = tmp_path / "instance"
    root.mkdir()
    assert import_volume(root, path, digest, max_bytes=1024)["restored"]
    assert (root / "data/file").read_bytes() == b"persistent"
    assert (root / "data").stat().st_mode & 0o777 == 0o700
    assert (root / "data/file").stat().st_uid == os.getuid()
    assert import_volume(root, path, digest, max_bytes=1024)["unchanged"]
    (root / "data/file").write_bytes(b"changed")
    with pytest.raises(ValueError, match="empty"):
        import_volume(root, path, digest, max_bytes=1024)


@pytest.mark.parametrize("name,kind", [
    ("data/../../escape", tarfile.REGTYPE),
    ("/escape", tarfile.REGTYPE),
    ("data/link", tarfile.SYMTYPE),
    ("data/hard", tarfile.LNKTYPE),
    ("data/device", tarfile.CHRTYPE),
])
def test_malicious_archives_do_not_publish_volume(tmp_path, name, kind):
    path, digest = archive(tmp_path, name, kind=kind)
    root = tmp_path / "instance"
    root.mkdir()
    with pytest.raises(ValueError):
        import_volume(root, path, digest, max_bytes=1024)
    assert not (root / "data").exists()
    assert not (root / ".cold-import").exists()


def test_size_and_digest_guards(tmp_path):
    path, digest = archive(tmp_path)
    root = tmp_path / "instance"
    root.mkdir()
    with pytest.raises(ValueError, match="checksum"):
        import_volume(root, path, "0" * 64, max_bytes=1024)
    with pytest.raises(ValueError, match="reservation"):
        import_volume(root, path, digest, max_bytes=1)
    assert not (root / "data").exists()


def test_running_source_is_rejected():
    from types import SimpleNamespace
    import json
    responses = iter([b"a" * 64, json.dumps([{
        "State": {"Running": True, "Restarting": False, "Status": "running"},
        "Image": "sha256:abc",
    }]).encode()])
    runtime = SimpleNamespace(run=lambda _: next(responses))
    with pytest.raises(ValueError, match="stopped"):
        require_stopped(runtime, SimpleNamespace(name="instance"))


def test_import_recovers_kill_after_volume_rename(tmp_path, monkeypatch):
    from agent.src.tasks.data import cold_archive as module
    path, digest = archive(tmp_path)
    root = tmp_path / "instance"
    root.mkdir()
    replace = module.os.replace
    def crash(source, target):
        replace(source, target)
        if target == root / "data":
            raise RuntimeError("crash after rename")
    monkeypatch.setattr(module.os, "replace", crash)
    with pytest.raises(RuntimeError):
        import_volume(root, path, digest, max_bytes=1024)
    monkeypatch.setattr(module.os, "replace", replace)
    assert import_volume(root, path, digest, max_bytes=1024)["unchanged"]


def test_export_recovers_kill_after_archive_rename(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from agent.src.tasks.data import cold_archive as module
    root = tmp_path / "instance"
    (root / "data").mkdir(parents=True)
    (root / "data/file").write_bytes(b"data")
    runtime = SimpleNamespace(root=tmp_path,
        write=lambda path, value: path.write_text(value),
        export_info=lambda path, identity: {"snapshotId": identity, "size": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    monkeypatch.setattr(module, "require_stopped", lambda *a, **k: ["immutable"])
    replace = module.os.replace
    def crash(source, target):
        replace(source, target)
        if str(target).endswith(".tar.gz"):
            raise RuntimeError("crash after rename")
    monkeypatch.setattr(module.os, "replace", crash)
    with pytest.raises(RuntimeError):
        module.export_volume(runtime, root, "snapshot", max_bytes=1024)
    monkeypatch.setattr(module.os, "replace", replace)
    result = module.export_volume(runtime, root, "snapshot", max_bytes=1024)
    assert result["images"] == ["immutable"]


def test_output_budget_bounds_compression_bytes_and_deadline():
    import time
    from agent.src.tasks.data.cold_archive import BoundedOutput
    target = io.BytesIO()
    writer = BoundedOutput(target, 3, time.monotonic() + 10)
    writer.write(b"123")
    with pytest.raises(ValueError, match="budget"):
        writer.write(b"4")
    assert target.getvalue() == b"123"
    with pytest.raises(ValueError, match="budget"):
        BoundedOutput(io.BytesIO(), 10, time.monotonic() - 1).write(b"1")
