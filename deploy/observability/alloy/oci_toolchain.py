"""Export the verified thin builder as a digest-pinned local OCI build context."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile


def sha(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def verify(root, image_id, layers):
    if any(path.is_symlink() for path in (root, root / 'blobs', root / 'blobs' / 'sha256', root / 'index.json')):
        raise ValueError('OCI layout cannot contain symlinks')
    for blob in (root / 'blobs' / 'sha256').iterdir():
        if blob.is_symlink() or not blob.is_file() or not re.fullmatch('[0-9a-f]{64}', blob.name) or sha(blob) != blob.name:
            raise ValueError('OCI blob checksum mismatch')
    if (root / 'index.json').stat().st_size > 65536:
        raise ValueError('Oversized OCI index')
    index = json.loads((root / 'index.json').read_bytes())
    if len(index['manifests']) != 1:
        raise ValueError('Expected exactly one toolchain manifest')
    digest = index['manifests'][0]['digest']
    if digest != image_id or not re.fullmatch('sha256:[0-9a-f]{64}', digest):
        raise ValueError('Invalid toolchain manifest digest')
    manifest_path = root / 'blobs' / 'sha256' / digest.split(':')[1]
    if manifest_path.stat().st_size > 1024 * 1024:
        raise ValueError('Oversized toolchain manifest')
    manifest = json.loads(manifest_path.read_bytes())
    for descriptor in (manifest['config'], *manifest['layers']):
        if not re.fullmatch('sha256:[0-9a-f]{64}', descriptor['digest']):
            raise ValueError('Invalid OCI descriptor digest')
        blob = root / 'blobs' / 'sha256' / descriptor['digest'].split(':')[1]
        if not blob.is_file() or blob.stat().st_size != descriptor['size']:
            raise ValueError('Missing or truncated OCI descriptor')
    config_path = root / 'blobs' / 'sha256' / manifest['config']['digest'].split(':')[1]
    if config_path.stat().st_size > 1024 * 1024 or len(manifest['layers']) != 1:
        raise ValueError('Invalid toolchain graph')
    config = json.loads(config_path.read_bytes())
    if (config['architecture'] != 'arm64' or config['os'] != 'linux'
            or config['rootfs']['diff_ids'] != layers
            or config['config']['Labels'].get('platform.alloy.toolchain') != 'bd570c68-linux-arm64-amd64-v1'):
        raise ValueError('Toolchain architecture, rootfs or provenance mismatch')
    return dict(imageId=image_id, manifestDigest=digest, configDigest=manifest['config']['digest'],
                diffIds=layers, allBlobHashesVerified=True,
                buildContext='oci-layout://' + str(root.absolute()) + '@' + digest)


def main():
    args = argparse.ArgumentParser()
    args.add_argument('--image', required=True)
    args.add_argument('--output', type=Path, required=True)
    args.add_argument('--verify-existing', action='store_true')
    value = args.parse_args()
    if not re.fullmatch('sha256:[0-9a-f]{64}', value.image):
        raise ValueError('An immutable image ID is required')
    image = json.loads(subprocess.check_output(['docker', 'image', 'inspect', value.image]))[0]
    if (image['Id'] != value.image or len(image['RootFS']['Layers']) != 1
            or image['Config']['Labels'].get('platform.alloy.toolchain') != 'bd570c68-linux-arm64-amd64-v1'):
        raise ValueError('Expected verified independent thin builder')
    if not value.verify_existing:
        value.output.mkdir(parents=True, exist_ok=False)
        process = subprocess.Popen(['docker', 'save', value.image], stdout=subprocess.PIPE)
        try:
            with tarfile.open(fileobj=process.stdout, mode='r|') as archive:
                for member in archive:
                    name = PurePosixPath(member.name)
                    if name.is_absolute() or '..' in name.parts:
                        raise ValueError('Unsafe archive path')
                    if member.isdir():
                        continue
                    if not member.isfile() or not 0 <= member.size < 8 * 1024**3:
                        raise ValueError('Unsafe archive member')
                    path = value.output / str(name)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(member) as source, path.open('xb') as target:
                        for block in iter(lambda: source.read(1024 * 1024), b''):
                            stat = os.statvfs(value.output)
                            if stat.f_bavail * stat.f_frsize < 9 * 1024**3:
                                raise RuntimeError('Preserve at least 8GiB free disk space')
                            target.write(block)
            if process.wait() != 0:
                raise RuntimeError('Docker toolchain export failed')
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=15)
    print(json.dumps(verify(value.output, value.image, image['RootFS']['Layers']), indent=2))


if __name__ == '__main__':
    main()
