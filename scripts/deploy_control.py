"""Deploy the control plane to an existing Docker VPS; optionally migrate local state.

Passwords are read from a private file, never command arguments or deployment context.
The local controller is stopped before moving its WireGuard identity.
"""
from __future__ import annotations
import argparse
import hashlib
import io
import os
from pathlib import Path
import shlex
import subprocess
import tarfile
import tempfile

from platform_backend.infrastructure.ssh import connect_ssh as _connect, upload_file as _upload


def source_archive(root):
    root = root.resolve()
    stream = io.BytesIO()
    allowed = ['backend', 'agent', 'frontend', 'deploy', 'compose.yaml', '.dockerignore']
    with tarfile.open(fileobj=stream, mode='w:gz') as archive:
        for item in allowed:
            path = root / item
            paths = sorted(path.rglob('*')) if path.is_dir() else [path]
            for file in paths:
                if (file.is_file() and not file.is_symlink() and not set(file.parts).intersection({'__pycache__', 'tests', 'node_modules', 'dist', '.venv', '.ruff_cache', '.pytest_cache', '.git', 'build'})
                    and not any(part.endswith(".egg-info") for part in file.parts)
                    and file.name != '.env' and not file.name.startswith('.env.')
                    and not any(parent.is_symlink() for parent in file.parents if parent != root)):
                    archive.add(file, arcname=str(file.relative_to(root)), recursive=False)
    return stream.getvalue()


def read_env(path):
    return dict(line.split('=', 1) for line in path.read_text().splitlines()
                if line and not line.startswith('#'))


def state_archive(root):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:gz') as archive:
        for file in sorted(root.rglob('*')):
            if not file.is_file() or file.is_symlink() or file.suffix == '.lock':
                continue
            info = archive.gettarinfo(str(file), arcname=str(file.relative_to(root)))
            info.mode = 0o600
            with file.open('rb') as data:
                archive.addfile(info, data)
    return stream.getvalue()


def deploy(args):
    root = Path(args.root).resolve()
    values = read_env(Path(args.env_file).expanduser())
    required = ('PLATFORM_CONTROL_TOKEN', 'PLATFORM_ENCRYPTION_KEY', 'POSTGRES_PASSWORD')
    if any(not values.get(k) for k in required):
        raise RuntimeError('Private environment lacks required control-plane credentials')
    credential = {'ssh_host': Path(args.host_file).read_text().strip(),
                  'ssh_user': 'root', 'password': Path(args.password_file).read_text().strip()}
    archive = source_archive(root)
    digest = hashlib.sha256(archive).hexdigest()
    with tempfile.TemporaryDirectory(prefix='platform-deploy-trust-') as trust:
        known = Path(args.known_hosts).expanduser() if args.known_hosts else None
        if known and known.exists():
            (Path(trust) / 'known_hosts').write_bytes(known.read_bytes())
        client, fingerprint = _connect(credential, trust)
        print('Control SSH fingerprint:', fingerprint, flush=True)
        try:
            # Refuse to replace the encryption material of an existing remote database.
            sftp = client.open_sftp()
            try:
                try:
                    with sftp.open('/etc/platform-control/config.env') as existing:
                        previous = dict(line.strip().split('=', 1) for line in existing.read().decode().splitlines() if line and not line.startswith('#'))
                    if any(previous.get(k) != values[k] for k in required):
                        raise RuntimeError('Remote control credentials differ; retained unchanged')
                except FileNotFoundError:
                    pass
                bundle = '/tmp/platform-control-' + os.urandom(12).hex()
                sftp.mkdir(bundle, mode=0o700)
            finally:
                sftp.close()
            _upload(client, bundle + '/source.tgz', archive)
            if args.import_local:
                compose = ['docker', 'compose', '--env-file', str(Path(args.env_file).expanduser()), '-f', str(root / 'compose.yaml')]
                subprocess.run(compose + ['stop', 'api', 'worker', 'mesh'], check=True, stdout=subprocess.DEVNULL)
                dump = subprocess.run(compose + ['exec', '-T', 'postgres', 'pg_dump', '-U', 'platform', '-d', 'platform', '--format=custom'], check=True, capture_output=True).stdout
                _upload(client, bundle + '/database.dump', dump)
                _upload(client, bundle + '/state.tgz', state_archive(Path(values['PLATFORM_STATE_DIRECTORY'])))
            values.update(PLATFORM_STATE_DIRECTORY='/var/lib/platform-control', PLATFORM_AGENT_SSH_FALLBACK='false')
            _upload(client, bundle + '/config.env', ''.join(k + '=' + v + '\n' for k, v in values.items()))
            script = installer(bundle, digest, args.import_local)
            _upload(client, bundle + '/install.sh', script, 0o700)
            _, stdout, stderr = client.exec_command('/bin/sh ' + shlex.quote(bundle + '/install.sh'), timeout=1800)
            for line in stdout:
                print(line.strip(), flush=True)
            code = stdout.channel.recv_exit_status()
            if code:
                raise RuntimeError('Remote deployment failed, exit ' + str(code) + '; inspect /var/log/platform-control-install.log')
        finally:
            client.close()


def installer(bundle, digest, importing):
    release = '/opt/platform-control/releases/' + digest[:16]
    restore = '''
if [ ! -f /var/lib/platform-control/import-complete ]; then
    count=$(compose exec -T postgres psql -U platform -d platform -Atc "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'")
    [ "$count" = 0 ] || { echo 'Refusing to overwrite nonempty remote database' >&2; exit 1; }
    echo restoring-database
    compose exec -T postgres pg_restore -U platform -d platform --no-owner --single-transaction --exit-on-error < "$BUNDLE/database.dump" >>"$LOG" 2>&1
    tar --no-same-owner -xzf "$BUNDLE/state.tgz" -C /var/lib/platform-control
    touch /var/lib/platform-control/import-complete
fi
''' if importing else ''
    return f'''#!/bin/sh
set -eu
umask 077
BUNDLE={shlex.quote(bundle)}
RELEASE={shlex.quote(release)}
CONFIG=/etc/platform-control/config.env
LOG=/var/log/platform-control-install.log
trap 'rm -rf -- "$BUNDLE"' EXIT
command -v docker >/dev/null
docker compose version >/dev/null
install -d -m 700 /etc/platform-control /var/lib/platform-control /opt/platform-control/releases
install -d -m 755 "$RELEASE"
printf '%s  %s\\n' '{digest}' "$BUNDLE/source.tgz" | sha256sum -c - >>"$LOG" 2>&1
tar --no-same-owner -xzf "$BUNDLE/source.tgz" -C "$RELEASE"
install -m 600 "$BUNDLE/config.env" "$CONFIG"
compose() {{ docker compose --env-file "$CONFIG" -p platform -f "$RELEASE/compose.yaml" "$@"; }}
echo building-control
compose build api worker mesh frontend projects-worker data-access-worker data-infra-worker >>"$LOG" 2>&1
echo starting-database
compose up -d postgres >>"$LOG" 2>&1
for attempt in $(seq 1 60); do
    if compose exec -T postgres pg_isready -U platform -d platform >>"$LOG" 2>&1; then break; fi
    sleep 2
done
{restore}
echo starting-control
compose up -d --wait --no-build >>"$LOG" 2>&1
ln -sfn "$RELEASE" /opt/platform-control/current
echo control-ready
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument('--host-file', required=True)
    parser.add_argument('--password-file', required=True)
    parser.add_argument('--env-file', required=True)
    parser.add_argument('--known-hosts')
    parser.add_argument('--import-local', action='store_true')
    deploy(parser.parse_args())


if __name__ == '__main__':
    main()
