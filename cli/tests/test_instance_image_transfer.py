"""Bounded SFTP image windows preserve the existing integrity/load boundary."""

from contextlib import contextmanager
from hashlib import sha256
import json
import stat
from types import SimpleNamespace

import pytest

from platform_cli.client import ClientError
from platform_cli.instance_replicas import transfer_image

IMAGE = 'sha256:' + 'a' * 64
MIB = 1024**2


def fixture(data, *, short=False, extra=False, before=None, after=None, corrupt=False, wrong_image=False):
    windows, events = [], []
    metadata = dict(st_size=len(data), st_mode=stat.S_IFREG | 0o600, st_mtime=100)
    class Stream:
        calls = 0
        def stat(self):
            self.calls += 1
            return SimpleNamespace(**(metadata | ((before if self.calls == 1 else after) or {})))
        def read(self, *args): pytest.fail('Serial SFTP.read must not be used')
        def prefetch(self, *args): pytest.fail('Whole-file prefetch must not be used')
        def readv(self, chunks, *, max_concurrent_prefetch_requests):
            assert max_concurrent_prefetch_requests == 32
            assert len(chunks) == 1 and sum(length for _, length in chunks) <= MIB
            windows.extend(chunks)
            offset, length = chunks[0]
            value = data[offset:offset + length]
            yield value[:-1] if short else value
            if extra: yield b'forbidden-extra'
    stream = Stream()
    class SFTP:
        @contextmanager
        def open(self, path, mode):
            assert path == '/qa/' + IMAGE[7:] + '.tar' and mode == 'rb'
            yield stream
    class Client:
        @contextmanager
        def open_sftp(self): yield SFTP()
    class Source:
        client = Client()
        def command(self, *args, **kwargs): events.append(('source', args))
    class Target:
        uploaded = None
        def put(self, path, remote):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            self.uploaded = path.read_bytes() + (b'corruption' if corrupt else b'')
            events.append(('put', remote))
        def command(self, *args, **kwargs):
            events.append(('target', args))
            if args[0] == 'sha256sum':
                assert kwargs['stdin'].decode().split()[0] == sha256(data).hexdigest()
                if sha256(self.uploaded).hexdigest() != kwargs['stdin'].decode().split()[0]:
                    raise ClientError('SHA256 mismatch')
            if args[:3] == ('docker', 'image', 'inspect'):
                return json.dumps([{'Id': IMAGE if not wrong_image else 'sha256:' + 'b'*64}])
    return SimpleNamespace(source=Source(), target=Target(), windows=windows, events=events, stream=stream)


def test_readv_download_uses_only_one_mib_windows_and_preserves_checksum_and_private_archive(tmp_path):
    data = b'x' * (2*MIB + 123)
    qa = fixture(data)
    transfer_image(qa.source, qa.target, '/qa', IMAGE, tmp_path)
    assert qa.windows == [(0, MIB), (MIB, MIB), (2*MIB, 123)]
    assert qa.stream.calls == 2 and qa.target.uploaded == data
    target_calls = [args for actor, args in qa.events if actor == 'target']
    assert target_calls[0][:2] == ('sha256sum', '-c')
    assert target_calls[1][:3] == ('docker', 'image', 'load')
    assert target_calls[2][:3] == ('docker', 'image', 'inspect')
    assert qa.events[-2][0] == 'source' and qa.events[-2][1][:2] == ('rm', '--')
    assert target_calls[-1][:2] == ('rm', '--')


@pytest.mark.parametrize('bad', ['short', 'extra'])
def test_short_or_extra_read_is_refused_before_any_upload(tmp_path, bad):
    qa = fixture(b'x'*(MIB+1), **{bad: True})
    with pytest.raises(ClientError, match='short or unexpected'): transfer_image(qa.source, qa.target, '/qa', IMAGE, tmp_path)
    assert qa.target.uploaded is None and not any(actor == 'target' for actor, _ in qa.events)
    assert len(qa.windows) == 1


@pytest.mark.parametrize('metadata', [dict(st_size=0), dict(st_size=-1), dict(st_size=True),
    dict(st_mode=stat.S_IFDIR | 0o600), dict(st_mode=stat.S_IFREG | 0o644)])
def test_open_handle_must_prove_private_regular_archive_with_positive_size(tmp_path, metadata):
    qa = fixture(b'data', before=metadata)
    with pytest.raises(ClientError, match='private regular'): transfer_image(qa.source, qa.target, '/qa', IMAGE, tmp_path)
    assert not qa.windows and qa.target.uploaded is None


@pytest.mark.parametrize('after', [dict(st_size=5), dict(st_mtime=101), dict(st_mode=stat.S_IFREG | 0o400)])
def test_changed_remote_file_is_refused_before_upload(tmp_path, after):
    qa = fixture(b'data', after=after)
    with pytest.raises(ClientError, match='changed during'): transfer_image(qa.source, qa.target, '/qa', IMAGE, tmp_path)
    assert qa.target.uploaded is None


def test_target_sha_failure_never_loads_archive(tmp_path):
    qa = fixture(b'data', corrupt=True)
    with pytest.raises(ClientError, match='SHA256 mismatch'): transfer_image(qa.source, qa.target, '/qa', IMAGE, tmp_path)
    assert not any(args[:3] == ('docker', 'image', 'load') for actor, args in qa.events if actor == 'target')


def test_loaded_image_still_requires_exact_original_immutable_id(tmp_path):
    qa = fixture(b'data', wrong_image=True)
    with pytest.raises(ClientError, match='Transferred image differs'): transfer_image(qa.source, qa.target, '/qa', IMAGE, tmp_path)
    assert not any(args[:2] == ('rm', '--') for actor, args in qa.events if actor == 'target')
