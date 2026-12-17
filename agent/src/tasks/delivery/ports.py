"""Private Docker publications, including recovery from a conflicting host port."""

import copy
import http.client
import json
import socket
from urllib.parse import quote


def port_conflict(info):
    error = (info or {}).get("State", {}).get("Error", "").lower()
    return any(
        s in error for s in ("port is already allocated", "address already in use")
    )


def free_port(ip):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as stream:
        stream.bind((ip, 0))
        return stream.getsockname()[1]


class DockerSocket(http.client.HTTPConnection):
    def __init__(self):
        super().__init__("localhost", timeout=35)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect("/var/run/docker.sock")


def docker_request(method, path, body=None):
    client = DockerSocket()
    try:
        client.request(
            method,
            path,
            None if body is None else json.dumps(body),
            {"Content-Type": "application/json"},
        )
        response = client.getresponse()
        data = response.read(1024 * 1024)
        if response.status >= 300:
            # Docker responses may include workload configuration. Keep them local.
            raise RuntimeError("Docker port recovery failed")
        return json.loads(data) if data else None
    finally:
        client.close()


def run_published(deployment, argv, target, command, *, publication=None):
    """Docker owns the final allocation; retry only a verified bind conflict."""
    if publication is not None and (
        type(publication) is not int
        or not 1024 <= publication <= 65535
        or publication in {1111, 18880}
    ):
        raise ValueError("Invalid fixed private publication")
    for _ in range(1 if publication is not None else 5):
        port = publication if publication is not None else free_port(deployment.ip)
        try:
            deployment.runtime.run(
                [*argv, "-p", f"{deployment.ip}:{port}:{target}/tcp", *command],
                timeout=120,
            )
            return
        except RuntimeError:
            failed = deployment.inspect()
            if not failed or failed["State"]["Running"] or not port_conflict(failed):
                raise
            deployment.remove()
    raise RuntimeError("No available private publication")


def recover_publication(deployment, info, target):
    """Recreate only an owned, stopped container whose explicit port is occupied.

    Configuration and credentials stay inside the agent. Preserve the old
    container until the replacement starts, and restore its name on failure.
    """
    if info["State"]["Running"] or not port_conflict(info):
        raise ValueError("Only stopped port-conflicted containers may be recovered")
    if set(info["HostConfig"].get("PortBindings") or {}) != {f"{int(target)}/tcp"}:
        raise ValueError("Unexpected workload publications")
    old_id = info["Id"]
    backup = deployment.name + "-port-" + old_id[:12]
    deployment.runtime.run(["docker", "rename", old_id, backup], timeout=15)
    created = None
    try:
        for _ in range(5):
            body = copy.deepcopy(info["Config"])
            body["HostConfig"] = copy.deepcopy(info["HostConfig"])
            # Docker image VOLUME declarations otherwise create fresh anonymous
            # volumes. Reattach every existing volume by its actual name.
            configured = {m["Target"] for m in body["HostConfig"].get("Mounts", [])}
            configured.update(
                b.split(":")[1] for b in body["HostConfig"].get("Binds") or []
            )
            for mount in info.get("Mounts", []):
                if mount["Type"] == "volume" and mount["Destination"] not in configured:
                    body["HostConfig"].setdefault("Mounts", []).append(
                        {
                            "Type": "volume",
                            "Source": mount["Name"],
                            "Target": mount["Destination"],
                            "ReadOnly": not mount["RW"],
                        }
                    )
            body["HostConfig"]["PortBindings"] = {
                f"{int(target)}/tcp": [
                    {"HostIp": deployment.ip, "HostPort": str(free_port(deployment.ip))}
                ]
            }
            if info["HostConfig"].get("NetworkMode") not in ("default", "bridge"):
                raise ValueError("Unsupported workload network")
            created = docker_request(
                "POST", "/containers/create?name=" + quote(deployment.name), body
            )["Id"]
            candidate = deployment.inspect()
            if candidate["Image"] != info["Image"]:
                raise ValueError("Workload image changed during port recovery")
            try:
                deployment.runtime.run(["docker", "start", created], timeout=35)
                result = deployment.state(target)
                try:
                    deployment.runtime.run(["docker", "rm", old_id], timeout=15)
                except RuntimeError:
                    pass  # The stopped backup is harmless; keep the live replacement.
                return result
            except RuntimeError:
                failed = deployment.inspect()
                if (
                    not failed
                    or failed["State"]["Running"]
                    or not port_conflict(failed)
                ):
                    raise
                deployment.remove()
                created = None
        raise RuntimeError("No available private publication")
    except Exception:
        if created is None:
            # A timed-out create may still have completed in Docker. Inspect
            # the owned name before restoring the stopped original's name.
            candidate = deployment.inspect()
            if candidate and candidate["Id"] != old_id:
                created = candidate["Id"]
        if created:
            deployment.remove()
        deployment.runtime.run(
            ["docker", "rename", old_id, deployment.name], timeout=15
        )
        raise
