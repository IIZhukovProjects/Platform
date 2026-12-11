"""Seed one verified public telemetry dependency into a new private registry."""

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit

URL = 'https://github.com/IIZhukovProjects/Platform/releases/download/alloy-v1.21.1-platform-wal1/platform-alloy-linux-amd64.docker.tar.gz'
ARCHIVE_SHA256 = '6335b923da04521546a4eb9739aac7c5f2ebc813ee77adc654431b666f294048'
ARCHIVE_BYTES = 390584469
MANIFEST = 'sha256:c57314c82c14c6843932fe384c3ac8802fd57750f5fd944de8d793254db20faa'
CONFIG = 'sha256:f61ae5bca945c60543a700a60da5d9ef9596beb1c64ab770040f558011804f49'
LOCAL_TAG = 'platform-alloy:wal-fix-bd570c68-20261211'
REPOSITORY = 'platform/observability-alloy'
LABELS = {'platform.observability.upstream': 'bd570c68ab36fd1328a7d50e79a4e70932a84c54',
          'platform.observability.wal-fix': 'missing-marker-replay-oldest-v1',
          'platform.observability.binary-sha256': 'de6a77ed065a44b063eb8446ffda6db4ab0906bd3b91372c359b37daf1851761'}
HOSTS = frozenset(('github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com'))


class ArtifactError(ValueError):
    """An operator-facing gate with a fixed message and no remote output."""


def public_url(url):
    value = urlsplit(url)
    if (value.scheme != 'https' or value.hostname not in HOSTS or value.port not in (None, 443)
            or value.username or value.password or value.fragment):
        raise ArtifactError('Public artifact requires an approved HTTPS origin')
    return url


class PublicRedirects(urllib.request.HTTPRedirectHandler):
    max_redirections = 3

    def redirect_request(self, request, response, code, message, headers, url):
        redirected = super().redirect_request(request, response, code, message, headers, public_url(url))
        if redirected is not None:
            for name in ('Authorization', 'Proxy-Authorization', 'Cookie'):
                redirected.remove_header(name)
        return redirected


def download(stream):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), PublicRedirects(),
                                         urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    digest, size, started = hashlib.sha256(), 0, time.monotonic()
    with opener.open(public_url(URL), timeout=30) as response:
        public_url(response.geturl())
        if response.status != 200:
            raise ArtifactError('Public artifact is not available')
        read = getattr(response, 'read1', response.read)
        while True:
            if time.monotonic() - started > 900:
                raise ArtifactError('Public artifact exceeds its download bound')
            chunk = read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > ARCHIVE_BYTES or time.monotonic() - started > 900:
                raise ArtifactError('Public artifact exceeds its download bound')
            digest.update(chunk); stream.write(chunk)
    if size != ARCHIVE_BYTES or digest.hexdigest() != ARCHIVE_SHA256 or time.monotonic() - started > 900:
        raise ArtifactError('Public artifact bytes or SHA256 differ')
    stream.flush(); os.fsync(stream.fileno()); stream.seek(0)


def docker(*args, stream=None):
    return subprocess.check_output(['docker', *args], stdin=stream, stderr=subprocess.DEVNULL, timeout=900)


def seed_local(server, configuration, root):
    host, port = server.split(':')
    address = ipaddress.IPv4Address(host)
    if (str(address) != host or not address.is_private or address.is_loopback or address.is_link_local
            or address.is_unspecified or address.is_multicast or not port.isdecimal()
            or not 1 <= int(port) <= 65535 or port != str(int(port))):
        raise ArtifactError('Expected a canonical private registry IPv4:port')
    configuration, root = Path(configuration), Path(root)
    if any(not path.is_absolute() or path.resolve() != path for path in (configuration, root)):
        raise ArtifactError('Expected canonical private installation paths')
    info = configuration.stat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ArtifactError('Expected an existing owner-private Docker configuration directory')
    with os.fdopen(os.open(configuration/'config.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) not in (0o400, 0o600) or info.st_size > 16384):
            raise ArtifactError('Unsafe existing private Docker configuration')
    if shutil.disk_usage(root).free < 4 * 1024**3 + ARCHIVE_BYTES:
        raise ArtifactError('Artifact import requires a 2GiB operating reserve and bounded load space')
    with tempfile.TemporaryDirectory(dir=root) as directory:
        with tempfile.TemporaryFile(dir=directory) as verified:
            download(verified)
            docker('load', stream=verified)  # The exact verified descriptor; no path reopen or raw tar copy.
    image = json.loads(docker('image', 'inspect', LOCAL_TAG))[0]
    if (image['Id'] not in (MANIFEST, CONFIG) or (image['Os'], image['Architecture']) != ('linux', 'amd64')
            or any(image['Config']['Labels'].get(key) != value for key, value in LABELS.items())):
        raise ArtifactError('Imported public image differs from the accepted artifact')
    target = server + '/' + REPOSITORY + ':v1.21.1-platform-wal1'
    docker('tag', image['Id'], target)
    pushed = docker('--config', str(configuration), 'push', target).decode()
    if set(re.findall(r'\bdigest:\s+(sha256:[a-f0-9]{64})\b', pushed)) != {MANIFEST}:
        raise ArtifactError('Registry changed the artifact manifest; this Docker store is unsupported')
    print(json.dumps({'artifact': REPOSITORY, 'manifestDigest': MANIFEST}))


def seed_alloy(node, server, configuration, root):
    print('Fetching and verifying the pinned public Alloy runtime artifact', flush=True)
    remote = root + '/runtime-artifacts.py'
    node.put(Path(__file__), remote, 0o600)
    node.command('python3', remote, server, configuration, root)


if __name__ == '__main__':
    try:
        seed_local(*sys.argv[1:])
    except ArtifactError as exc:
        raise SystemExit(str(exc)) from None
    except Exception:
        raise SystemExit('Verified runtime artifact bootstrap failed; no official-image fallback') from None
