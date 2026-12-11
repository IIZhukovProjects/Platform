"""Flatten only the owned public upstream toolchain, retaining Linux ARM/amd64.

No host mounts, no registry credentials, no global pruning. The returned image
has one independent rootfs layer. Remove the original only after verifying it.
"""

import argparse
import json
import os
from pathlib import Path
import subprocess
import time
import tempfile

SOURCE = 'grafana/alloy-build-image:v0.1.37@sha256:716ebb596222e7d046384e7bcc908ad8db8e1eaf5efb89bef3183d8c9fdf6c54'
TAG = 'platform-alloy-toolchain:bd570c68-linux-arm64-amd64-v1'
NAME = 'platform-alloy-toolchain-flatten-20261211'
PRUNE = (
    '/usr/freebsd', '/usr/osxcross',
    '/usr/lib/gcc-cross/s390x-linux-gnu', '/usr/lib/gcc-cross/i686-linux-gnu',
    '/usr/lib/gcc-cross/arm-linux-gnueabi', '/usr/lib/gcc-cross/arm-linux-gnueabihf',
    '/usr/lib/gcc-cross/powerpc64le-linux-gnu',
    '/usr/lib/gcc/i686-w64-mingw32', '/usr/lib/gcc/x86_64-w64-mingw32',
    '/usr/i686-w64-mingw32', '/usr/x86_64-w64-mingw32', '/usr/share/mingw-w64',
    '/usr/s390x-linux-gnu', '/usr/i686-linux-gnu', '/usr/arm-linux-gnueabi',
    '/usr/arm-linux-gnueabihf', '/usr/powerpc64le-linux-gnu',
)


def docker(*args, **kwargs):
    return subprocess.check_output(['docker', *args], text=True, **kwargs).strip()


def free():
    stat = os.statvfs(tempfile.gettempdir())
    return stat.f_bavail * stat.f_frsize


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', type=Path, required=True)
    report = parser.parse_args().report
    if not report.parent.is_dir() or report.exists():
        raise ValueError('Select a new report file in an existing output directory')
    if free() < 12 * 1024**3:
        raise RuntimeError('Need 12GiB free before flattening; preserve 8GiB reserve')
    identity = docker('create', '--platform=linux/arm64', '--name', NAME, '--label', 'run-scope=platform-alloy-thin-toolchain',
        '--network', 'none', '--memory=256m', '--pids-limit=64', '--entrypoint', 'sleep', SOURCE, 'infinity')
    try:
        row = json.loads(docker('inspect', identity))[0]
        if row['Name'] != '/' + NAME or row['Mounts'] or row['Config']['Image'] != SOURCE:
            raise RuntimeError('Owned isolated source container identity mismatch')
        docker('start', identity)
        # Deliberately retain /usr/x86_64-linux-gnu, gcc-cross/x86_64-linux-gnu,
        # native aarch64 gcc/libc, all includes, Go, Node, viceroycc and systemd.
        docker('exec', identity, 'rm', '-rf', '--', *PRUNE)
        version = docker('exec', identity, 'go', 'version')
        if 'go1.27.3 linux/arm64' not in version:
            raise RuntimeError('Unexpected Go toolchain')
        probe = b'int main(void) { return 0; }\n'
        for arch in ('arm64', 'amd64'):
            subprocess.run(['docker', 'exec', '-i', '-e', 'GOOS=linux', '-e', 'GOARCH=' + arch,
                identity, 'viceroycc', '-x', 'c', '-', '-o', '/tmp/probe-' + arch], input=probe, check=True)
        architectures = docker('exec', identity, 'file', '/tmp/probe-arm64', '/tmp/probe-amd64')
        if 'ARM aarch64' not in architectures or 'x86-64' not in architectures:
            raise RuntimeError('Native/cross CGO compiler architecture mismatch')
        docker('exec', identity, 'rm', '/tmp/probe-arm64', '/tmp/probe-amd64')
        exporter = subprocess.Popen(['docker', 'export', identity], stdout=subprocess.PIPE)
        importer = subprocess.Popen(['docker', 'import', '--platform=linux/arm64',
            '--change', 'ENV PATH=/usr/local/go/bin:/go/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
            '--change', 'ENV CC=viceroycc', '--change', 'ENV GOPATH=/go',
            '--change', 'LABEL platform.alloy.toolchain=bd570c68-linux-arm64-amd64-v1', '-', TAG],
            stdin=exporter.stdout, stdout=subprocess.PIPE)
        exporter.stdout.close()
        minimum = free()
        try:
            while importer.poll() is None:
                minimum = min(minimum, free())
                if minimum < 9 * 1024**3:
                    raise RuntimeError('Stopped flattening to preserve 8GiB disk reserve')
                time.sleep(1)
            image_id = importer.communicate(timeout=10)[0].decode().strip()
            if importer.returncode or exporter.wait(timeout=10):
                raise RuntimeError('Toolchain flatten/import failed')
        finally:
            for process in (exporter, importer):
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=15)
        image = json.loads(docker('image', 'inspect', TAG))[0]
        if image['Id'] != image_id or len(image['RootFS']['Layers']) != 1:
            raise RuntimeError('Flattened image is not independent')
        if docker('run', '--rm', '--network', 'none', '--entrypoint', 'go', TAG, 'version') != version:
            raise RuntimeError('Flattened Go verification failed')
        imported_probes = {}
        for arch, expected in (('arm64', 'ARM aarch64'), ('amd64', 'x86-64')):
            output = subprocess.check_output(['docker', 'run', '-i', '--rm', '--network', 'none',
                '--memory=256m', '--pids-limit=64', '-e', 'GOOS=linux', '-e', 'GOARCH=' + arch,
                '--entrypoint', 'sh', image_id, '-c',
                'viceroycc -x c -o /tmp/probe - && file /tmp/probe'], input=probe).decode()
            if expected not in output:
                raise RuntimeError('Imported compiler environment is incomplete')
            imported_probes[arch] = output.strip()
        report.write_text(json.dumps({'result': 'passed', 'source': SOURCE, 'imageId': image_id,
            'tag': TAG, 'rootfsLayers': image['RootFS']['Layers'], 'removedUnusedTargetPaths': PRUNE,
            'goVersion': version, 'cgoCompilerProbes': architectures, 'minimumFreeBytes': minimum,
            'postImportCgoCompilerProbes': imported_probes,
            'globalPrune': False, 'upstreamSourceFeaturesChanged': False}, indent=2) + '\n')
        print(json.dumps({'result': 'passed', 'imageId': image_id, 'tag': TAG, 'minimumFreeBytes': minimum}))
    finally:
        docker('rm', '-f', identity)


if __name__ == '__main__':
    main()
