"""Warm component exports with make's exact flags and bounded per-package WORK."""

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time


def source_fingerprint(root):
    value = hashlib.sha256()
    files = 0
    for path in sorted(root.rglob('*')):
        if not (path.suffix == '.go' or path.name in ('go.mod', 'go.sum')):
            continue
        if not path.is_file() or path.is_symlink():
            continue
        value.update(str(path.relative_to(root)).encode() + b'\0')
        value.update(hashlib.sha256(path.read_bytes()).digest())
        files += 1
    return dict(sha256=value.hexdigest(), files=files)


def main():
    root = Path.cwd()
    before = source_fingerprint(root)
    plan = subprocess.check_output(['make', '-n', 'alloy', *sys.argv[1:]], text=True)
    commands = [line for line in plan.splitlines() if line.startswith('cd ./collector && ') and ' go build ' in line]
    if len(commands) != 1:
        raise RuntimeError('Expected exactly one canonical make alloy build command')
    words = shlex.split(commands[0])
    if words[:3] != ['cd', './collector', '&&']:
        raise RuntimeError('Unexpected canonical build directory')
    go_index = words.index('go', 3)
    environment = dict(os.environ)
    for assignment in words[3:go_index]:
        name, value = assignment.split('=', 1)
        if not re.fullmatch('[A-Z_]+', name):
            raise RuntimeError('Unexpected make build environment')
        environment[name] = value
    arguments = words[go_index:]
    if arguments[:2] != ['go', 'build'] or arguments[-3:] != ['-o', '../build/alloy', '.']:
        raise RuntimeError('Unexpected canonical make alloy output')
    flags = arguments[2:-3]  # Preserve every build flag, including future trimpath changes.
    collector = root / 'collector'
    effective = json.loads(subprocess.check_output(
        ['go', 'env', '-json', 'GOOS', 'GOARCH', 'CGO_ENABLED', 'CC', 'GOFLAGS', 'GOEXPERIMENT'],
        cwd=collector, env=environment, text=True))
    if effective['GOOS'] != 'linux' or effective['GOARCH'] != 'amd64' or effective['CGO_ENABLED'] != '1':
        raise RuntimeError('Prewarm must use the final Linux AMD64 CGO target')
    graph = subprocess.check_output(['go', 'list', '-deps', '-f', '{{.ImportPath}}', *flags, '.'],
        cwd=collector, env=environment, text=True).splitlines()
    # OCB's standalone factories are direct imports of collector/main, but
    # some have no River component wrapper. Include those exact dependencies
    # too, never the main package itself or an invented list of SDK modules.
    direct = subprocess.check_output(['go', 'list', '-f', '{{join .Imports "\\n"}}', *flags, '.'],
        cwd=collector, env=environment, text=True).splitlines()
    direct = {name for name in direct if '.' in name.split('/', 1)[0]}
    if not direct or not direct.issubset(graph):
        raise RuntimeError('Direct library imports must belong to the same actual dependency graph')
    packages = [name for name in graph if name.startswith('github.com/grafana/alloy/internal/component/') or name in direct]
    probe_package = 'github.com/grafana/alloy/internal/component/common/config'
    if probe_package not in packages:
        raise RuntimeError('Expected component reuse probe is absent from the actual dependency graph')
    probe_only = os.environ.get('PREWARM_PROBE_ONLY', '0')
    if probe_only not in ('0', '1'):
        raise ValueError('Invalid prewarm probe mode')
    report = dict(canonicalMakeCommand=commands[0], exactBuildFlags=flags,
        effectiveGoEnvironment=effective, componentCount=len(packages), probeOnly=probe_only == '1',
        directMainLibraryImports=sorted(direct), warmed=[], sourceFingerprintBefore=before,
        sourceOrGoSumChanged=None, runtimeTargetChanged=False)
    path = Path('/tmp/prewarm-report.json')
    with tempfile.TemporaryDirectory(prefix='alloy-prewarm-probe-') as work:
        probe_environment = {**environment, 'GOTMPDIR': work}
        probe = subprocess.run(['go', 'build', '-x', *flags, probe_package], cwd=collector,
            env=probe_environment, capture_output=True, text=True)
    compiler_calls = re.findall(r'/pkg/tool/[^/\s]+/(?:compile|cgo|asm)(?:\s|$)', probe.stderr)
    report['reuseProbe'] = dict(package=probe_package, exitCode=probe.returncode,
        compilerCalls=len(compiler_calls), stderr=probe.stderr)
    report['sourceFingerprintAfter'] = source_fingerprint(root)
    report['sourceOrGoSumChanged'] = before != report['sourceFingerprintAfter']
    path.write_text(json.dumps(report, indent=2) + '\n')
    if report['sourceOrGoSumChanged']:
        raise RuntimeError('Prewarm changed canonical Go source or module checksums')
    if probe.returncode or compiler_calls:
        raise RuntimeError('First component probe did not reuse the existing final-build cache')
    print(json.dumps({key: value for key, value in report.items() if key != 'warmed'}), flush=True)
    if probe_only == '1':
        return
    for index, package in enumerate(packages, 1):
        print(f'prewarm {index}/{len(packages)} {package}', flush=True)
        started = time.monotonic()
        # Go's WORK and any leftover subprocess scratch are released between
        # packages. Only the same named compiler/module caches persist.
        with tempfile.TemporaryDirectory(prefix='alloy-prewarm-') as work:
            subprocess.run(['go', 'build', *flags, package], cwd=collector,
                env={**environment, 'GOTMPDIR': work}, check=True)
        report['warmed'].append(dict(package=package, seconds=round(time.monotonic() - started, 3)))
        path.write_text(json.dumps(report, indent=2) + '\n')
    report['sourceFingerprintAfter'] = source_fingerprint(root)
    report['sourceOrGoSumChanged'] = before != report['sourceFingerprintAfter']
    path.write_text(json.dumps(report, indent=2) + '\n')
    if report['sourceOrGoSumChanged']:
        raise RuntimeError('Prewarm changed canonical Go source or module checksums')
    print(json.dumps(dict(prewarm='passed', componentCount=len(packages), effectiveGoEnvironment=effective)), flush=True)


if __name__ == '__main__':
    main()
