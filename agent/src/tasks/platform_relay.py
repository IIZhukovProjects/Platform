"""Adopt only the installer's API-only relay when its hub gains an API."""

import hashlib
import json
import re
import stat
from ipaddress import IPv4Address
from pathlib import Path

# Narrow legacy installer image proven independently before takeover.
# New installer images require a separately reviewed immutable binding.
TRUSTED_IMAGES = frozenset({'sha256:901e593c95dc85f5a729f5765516321366ef4ac401821431d408897e95287d0a'})


def configuration(address, upstreams):
    address = str(IPv4Address(address))
    upstreams = [str(IPv4Address(value)) for value in upstreams]
    assert upstreams and len(upstreams) == len(set(upstreams)) and address not in upstreams, 'Invalid private API relay endpoints'
    servers = ' '.join(f'server {value}:8000 max_fails=1 fail_timeout=5s;' for value in upstreams)
    return f"""
worker_processes 1;
events {{ worker_connections 1024; }}
http {{
    access_log off;
    upstream platform {{ {servers} }}
    server {{
        listen {address}:8000;
        location / {{
            proxy_pass http://platform;
            proxy_http_version 1.1;
            proxy_next_upstream error timeout http_502 http_503 http_504;
        }}
    }}
}}
""".encode()


def fingerprint(row):
    mounts = sorted(row['Mounts'], key=lambda item: item['Destination'])
    raw = json.dumps({'image': row['Image'], 'config': row['Config'], 'host': row['HostConfig'], 'mounts': mounts}, sort_keys=True).encode()
    return hashlib.sha256(raw).hexdigest()


def discover(request, command, *, owner=0):
    """No mutation: unknown listeners or changed installer artifacts fail closed."""
    project = request['project']
    assert project.startswith('pd-') and re.fullmatch(r'[a-zA-Z0-9_-]+', project), 'Invalid installation project'
    name = project[3:] + '-mesh-api'
    identifiers = command(['docker', 'ps', '-aq', '--no-trunc', '--filter', 'name=^/' + name + '$']).decode().split()
    if not identifiers:
        return None
    assert len(identifiers) == 1, 'Ambiguous private API relay'
    row, = json.loads(command(['docker', 'inspect', identifiers[0]]))
    assert row['Id'] == identifiers[0] and re.fullmatch(r'[a-f0-9]{64}', row['Id']), 'Private API relay identity differs'
    assert row['Name'] == '/' + name, 'Private API relay name differs'
    assert row['Image'] in TRUSTED_IMAGES, 'Private API relay image is not a trusted installer image'
    image, = json.loads(command(['docker', 'image', 'inspect', row['Image']]))
    assert image['Id'] == row['Image'], 'Private API relay image differs'
    expected = image['Config']
    assert (row['Config'].get('Labels') or {}) == (expected.get('Labels') or {}), 'Private API relay labels differ from the trusted image'
    assert row['Config']['Cmd'] == ['nginx', '-c', '/mesh-api/nginx.conf', '-g', 'daemon off;'], 'Not an API-only relay process'
    for key in ('Entrypoint', 'Env', 'User', 'WorkingDir', 'StopSignal'):
        assert (row['Config'].get(key) or None) == (expected.get(key) or None), 'Private API relay process override'
    host = row['HostConfig']
    assert host['NetworkMode'] == 'host' and host['RestartPolicy'] == {'Name': 'unless-stopped', 'MaximumRetryCount': 0}, 'Private API relay runtime differs'
    assert not any(host.get(k) for k in ('Privileged', 'PidMode')) and host.get('IpcMode', 'private') == 'private', 'Private API relay namespace differs'
    assert not any(host.get(k) for k in ('CapAdd', 'Devices', 'VolumesFrom')), 'Private API relay has additional privileges'
    directory = Path(request['installationRoot']) / 'mesh-api'
    assert directory.resolve() == directory and directory.is_dir(), 'Private API relay directory differs'
    info = directory.stat()
    assert info.st_uid == owner and stat.S_IMODE(info.st_mode) == 0o700, 'Private API relay directory is not closed'
    assert len(row['Mounts']) == 1, 'Private API relay has extra mounts'
    mount, = row['Mounts']
    assert mount['Type'] == 'bind' and mount['Source'] == str(directory) and mount['Destination'] == '/mesh-api' and not mount['RW'], 'Private API relay bind differs'
    path = directory / 'nginx.conf'
    assert path.resolve() == path, 'Private API relay file traverses a symlink'
    info = path.stat()
    assert stat.S_ISREG(info.st_mode) and info.st_uid == owner and info.st_nlink == 1 and not info.st_mode & 0o022 and info.st_size <= 4096, 'Private API relay file is unsafe'
    raw = path.read_bytes()
    assert raw == configuration(request['target']['mesh'], request.get('upstreams', [request['source']['mesh']])), 'Private API relay config is not the expected sole API upstream'
    state = row['State']
    assert not state.get('Paused') and not state.get('Restarting'), 'Private API relay is transitioning'
    if state['Running']:
        mounted = Path('/proc') / str(state['Pid']) / 'root/mesh-api/nginx.conf'
        actual = mounted.stat()
        assert (actual.st_dev, actual.st_ino) == (info.st_dev, info.st_ino) and mounted.read_bytes() == raw, 'Private API relay loaded file differs'
        listeners = command(['ss', '-H', '-ltnp', 'sport = :8000']).decode().splitlines()
        assert listeners, 'Private API relay has no listener'
        namespace = (Path('/proc') / str(state['Pid']) / 'ns/pid').stat().st_ino
        for line in listeners:
            fields = line.split()
            assert len(fields) >= 5 and fields[3] == request['target']['mesh'] + ':8000', 'Another listener occupies the API port'
            processes = re.findall(r'pid=([0-9]+)', line)
            assert processes and all((Path('/proc') / value / 'ns/pid').stat().st_ino == namespace for value in processes), 'API listener does not belong to the private relay'
        # Nginx keeps the parsed configuration in memory. Refuse a file changed
        # after process start rather than assuming it reloaded those bytes.
        from datetime import datetime
        started = datetime.fromisoformat(state['StartedAt'].replace('Z', '+00:00')).timestamp()
        assert max(info.st_mtime, info.st_ctime) <= started, 'Private API relay config changed after startup'
    return {'id': row['Id'], 'fingerprint': fingerprint(row), 'started': state['StartedAt'],
        'running': state['Running'], 'configurationHash': hashlib.sha256(raw).hexdigest()}


def checked(request, expected, command, *, owner=0):
    actual = discover(request, command, owner=owner)
    assert actual and {k: v for k, v in actual.items() if k != 'running'} == {k: v for k, v in expected.items() if k != 'running'}, 'Private API relay changed concurrently'
    return actual


def transition(request, expected, running, command, *, owner=0):
    actual = checked(request, expected, command, owner=owner)
    if actual['running'] != running:
        command(['docker', 'start', actual['id']] if running else ['docker', 'stop', '--time', '90', actual['id']], timeout=100)
        changed = discover(request, command, owner=owner)
        assert changed and changed['id'] == actual['id'] and changed['fingerprint'] == actual['fingerprint'] and changed['configurationHash'] == actual['configurationHash'] and changed['running'] == running, 'Private API relay transition differs'
        return changed
    return actual


# Native entry points use the same narrow installer provenance checks above.
def native_request(runtime, runtime_id):
    if not re.fullmatch(r"ctl-[a-f0-9]{16}", runtime_id):
        raise ValueError("Invalid installation runtime")
    name = runtime_id + "-mesh-api"
    ids = runtime.run(["docker", "ps", "-aq", "--no-trunc", "--filter", "name=^/" + name + "$"]).decode().split()
    if len(ids) != 1:
        raise ValueError("Exactly one owned private API relay is required")
    row, = json.loads(runtime.run(["docker", "inspect", ids[0]]))
    mounts = row.get("Mounts", [])
    if len(mounts) != 1:
        raise ValueError("Private API relay mount is ambiguous")
    directory = Path(mounts[0]["Source"])
    if not re.fullmatch(r"/opt/platform-installation/[a-zA-Z0-9_-]{1,60}/mesh-api", str(directory)):
        raise ValueError("Unsupported private API relay installation path")
    raw = (directory / "nginx.conf").read_bytes()
    upstreams = re.findall(rb"server ([0-9.]+):8000 max_fails=1 fail_timeout=5s;", raw)
    upstreams = [value.decode() for value in upstreams]
    return {"project": "pd-" + runtime_id, "installationRoot": str(directory.parent),
            "target": {"mesh": runtime.settings.private_ip}, "source": {"mesh": upstreams[0] if upstreams else ""}, "upstreams": upstreams}


def native_inspect(runtime, runtime_id):
    request = native_request(runtime, runtime_id)
    result = discover(request, runtime.run)
    if not result or not result["running"]:
        raise ValueError("Private API relay is not running")
    return {**result, "runtimeId": runtime_id, "imageId": next(iter(TRUSTED_IMAGES)),
            "upstreams": request["upstreams"], "hubMesh": request["target"]["mesh"]}


def native_retarget(runtime, body):
    import fcntl
    identity, expected = body["migrationId"], body["proof"]
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,90}", identity):
        raise ValueError("Invalid parent migration")
    request = native_request(runtime, expected["runtimeId"])
    before = expected["upstreams"]
    source, target = str(IPv4Address(body["sourceMesh"])), str(IPv4Address(body["targetMesh"]))
    if source not in before or target in before or target == request["target"]["mesh"]:
        raise ValueError("Private relay endpoint replacement is ambiguous")
    after = [target if address == source else address for address in before]
    directory = runtime.root / "platform-relays" / identity
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        plan = directory / "intent.json"
        if plan.exists() and json.loads(plan.read_text()) != body:
            raise ValueError("Private relay journal belongs to another request")
        if not plan.exists():
            actual = native_inspect(runtime, expected["runtimeId"])
            if actual != expected:
                raise ValueError("Private relay changed after approval")
            runtime.write(plan, json.dumps(body, sort_keys=True))
        row, = json.loads(runtime.run(["docker", "inspect", expected["id"]]))
        if fingerprint(row) != expected["fingerprint"]:
            raise ValueError("Private relay runtime changed")
        path = Path(request["installationRoot"]) / "mesh-api/nginx.conf"
        current = path.read_bytes()
        original = configuration(request["target"]["mesh"], before)
        desired = configuration(request["target"]["mesh"], after)
        if current == original:
            runtime.write(path, desired.decode())
        elif current != desired:
            raise ValueError("Private relay file changed outside approved transition")
        receipt = directory / "receipt.json"
        if not receipt.exists():
            runtime.run(["docker", "exec", expected["id"], "nginx", "-t", "-c", "/mesh-api/nginx.conf"])
            runtime.run(["docker", "restart", "--time", "30", expected["id"]], timeout=60)
        actual = native_inspect(runtime, expected["runtimeId"])
        if actual["upstreams"] != after or actual["id"] != expected["id"] or actual["fingerprint"] != expected["fingerprint"]:
            raise ValueError("Private relay retarget proof differs")
        runtime.write(receipt, json.dumps(actual, sort_keys=True))
        return actual


def install_native_routes(app, auth, runtime):
    from fastapi import Depends, HTTPException
    from pydantic import BaseModel, ConfigDict, Field
    class Inspect(BaseModel):
        model_config = ConfigDict(extra="forbid")
        runtimeId: str = Field(pattern=r"^ctl-[a-f0-9]{16}$")
    class Retarget(BaseModel):
        model_config = ConfigDict(extra="forbid")
        migrationId: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,90}$")
        proof: dict
        sourceMesh: str
        targetMesh: str
    def guarded(call):
        try:
            return call()
        except Exception:
            raise HTTPException(409, "Private API relay provenance or handover requires inspection") from None
    @app.post("/v1/platform/private-relay/inspect", dependencies=[Depends(auth)])
    def inspect(body: Inspect):
        return guarded(lambda: native_inspect(runtime, body.runtimeId))
    @app.post("/v1/platform/private-relay/retarget", dependencies=[Depends(auth)])
    def retarget(body: Retarget):
        return guarded(lambda: native_retarget(runtime, body.model_dump()))
