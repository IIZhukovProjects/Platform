from hashlib import sha256
import os
import pytest

from platform_cli.postgres_volume import VolumeAdoptionError, adopt_retained_volume


def prepared(tmp_path):
    old, new = tmp_path / 'standby', tmp_path / 'managed'
    old.mkdir(mode=0o700)
    data = old / 'data'
    data.mkdir(mode=0o700)
    (data / 'global').mkdir()
    (data / 'pg_tblspc').mkdir()
    (data / 'pg_wal').mkdir()
    (data / 'global/pg_control').write_bytes(b'c' * 8192)
    (data / 'PG_VERSION').write_bytes(b'17\n')
    (data / 'business-data').write_bytes(b'retained acceptance rows')
    info = data.stat()
    args = dict(plan_hash='a' * 64, system_identifier='7708026981054193700', promoted_timeline=2,
                control_hash=sha256(b'c' * 8192).hexdigest(), device=info.st_dev, inode=info.st_ino,
                data_uid=info.st_uid, verify_control=lambda p: dict(
                    systemIdentifier='7708026981054193700', timeline=2, state='shut down'))
    return old, new, args


def test_directory_is_moved_with_same_inode_and_old_path_cannot_be_seeded(tmp_path):
    old, new, args = prepared(tmp_path)
    first = adopt_retained_volume(old, new, **args)
    assert first['adopted'] and not first['resumed']
    assert (new / 'data').stat().st_ino == args['inode']
    assert (new / 'data/business-data').read_bytes() == b'retained acceptance rows'
    assert [p.name for p in (old / 'data').iterdir()] == ['.retired-primary-move']
    assert not (old / 'data/PG_VERSION').exists()
    again = adopt_retained_volume(old, new, **args)
    assert again['resumed']


def test_lost_rename_response_is_reconciled_without_copy_or_second_move(tmp_path, monkeypatch):
    old, new, args = prepared(tmp_path)
    real = os.rename
    calls = []

    def lost(src, dst):
        calls.append((src, dst))
        real(src, dst)
        raise TimeoutError('Lost response after directory rename')

    monkeypatch.setattr(os, 'rename', lost)
    with pytest.raises(TimeoutError):
        adopt_retained_volume(old, new, **args)
    assert (new / 'data').stat().st_ino == args['inode']
    assert not (old / 'data').exists()
    monkeypatch.setattr(os, 'rename', real)
    assert adopt_retained_volume(old, new, **args)['resumed']
    assert len(calls) == 1
    assert (old / 'data/.retired-primary-move').exists()


@pytest.mark.parametrize('bad', ['identity', 'control', 'standby', 'pid', 'tablespace', 'wal-link'])
def test_unknown_unpromoted_or_running_data_never_moves(tmp_path, bad):
    old, new, args = prepared(tmp_path)
    if bad == 'identity':
        args['inode'] += 1
    elif bad == 'control':
        args['control_hash'] = '0' * 64
    elif bad == 'standby':
        (old / 'data/standby.signal').touch()
    elif bad == 'pid':
        (old / 'data/postmaster.pid').write_text('123')
    elif bad == 'tablespace':
        (old / 'data/pg_tblspc/123').symlink_to(tmp_path)
    else:
        (old / 'data/pg_wal').rmdir()
        (old / 'data/pg_wal').symlink_to(tmp_path)
    with pytest.raises(VolumeAdoptionError):
        adopt_retained_volume(old, new, **args)
    assert (old / 'data/business-data').exists()
    assert not new.exists()
    assert not (old / 'retained-adoption.json').exists()


def test_existing_target_is_never_overwritten_even_when_empty(tmp_path):
    old, new, args = prepared(tmp_path)
    new.mkdir(mode=0o700)
    with pytest.raises(VolumeAdoptionError, match='already exists'):
        adopt_retained_volume(old, new, **args)
    assert not (old / 'retained-adoption.json').exists()


def test_another_plan_or_later_database_restart_cannot_repeat_adoption(tmp_path):
    old, new, args = prepared(tmp_path)
    adopt_retained_volume(old, new, **args)
    with pytest.raises(VolumeAdoptionError, match='another plan'):
        adopt_retained_volume(old, new, **{**args, 'plan_hash': 'b' * 64})
    (new / 'data/postmaster.pid').write_text('new actual server')
    with pytest.raises(VolumeAdoptionError, match='stopped promoted'):
        adopt_retained_volume(old, new, **args)
    assert (new / 'data/business-data').exists()


def test_no_fresh_or_unstopped_control_proof_prevents_adoption(tmp_path):
    old, new, args = prepared(tmp_path)
    args['verify_control'] = lambda p: dict(systemIdentifier=args['system_identifier'], timeline=1, state='in production')
    with pytest.raises(VolumeAdoptionError, match='planned promotion'):
        adopt_retained_volume(old, new, **args)
    assert not new.exists()
