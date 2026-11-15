"""In-process synthetic agent: reads/receipts only, never shell/SSH/HTTP execution."""

from copy import deepcopy
import json
import time
from urllib.parse import urlsplit, parse_qs
from platform_backend.infrastructure.vps.client import AgentHTTPError
from platform_backend.modules.vps import service, repository


class SimulatedAgent:
    def __init__(self, runtime, url, token):
        self.runtime = runtime
        self.host = next(
            (
                h
                for h in runtime.store.list_hosts()
                if h["mesh_ip"] == urlsplit(url).hostname
            ),
            None,
        )
        if self.host is None:
            raise AgentHTTPError(404)
        expected = runtime.store.decrypt(self.host["credential"])["agent_token"]
        if token != expected:
            raise AgentHTTPError(401)

    def close(self):
        pass

    def request(self, method, path, data=None):
        result = self._request(method, path, data)
        if isinstance(result, dict):
            result["_transport"] = {"mode": "wireguard", "degraded": False}
        return result

    def _request(self, method, path, data=None):
        parsed = urlsplit(path)
        parts = parsed.path.strip("/").split("/")
        host_id = self.host["id"]
        readers = {
            "/v1/identity": lambda: self.runtime.identity(host_id),
            "/v1/system": lambda: self.runtime.inventory(host_id),
            "/v1/system/observation": lambda: self.runtime.inventory(host_id),
            "/v1/projects": lambda: {
                "projects": deepcopy(self.runtime.projects.get(host_id, [])),
                "observedAt": time.time(),
            },
            "/v1/configuration": lambda: self.runtime.configuration_status(host_id),
            "/v1/ingress/routes": lambda: {
                "generation": 1,
                "routes": deepcopy(self.runtime.routes.get(host_id, [])),
            },
        }
        if method == "GET" and parsed.path in readers:
            return readers[parsed.path]()
        if method == "GET" and len(parts) == 3 and parts[1] == "projects":
            project = next(
                (
                    p
                    for p in self.runtime.projects.get(host_id, [])
                    if p["projectId"] == parts[2]
                ),
                None,
            )
            if project is None:
                raise AgentHTTPError(404)
            return {
                "projectId": project["projectId"],
                "observedAt": time.time(),
                "containers": deepcopy(project["containers"]),
            }
        if len(parts) >= 3 and parts[1] == "commands":
            identity = parts[2]
            receipt = self.runtime.receipts.get(identity)
            if receipt is None or self.runtime.receipt_hosts[identity] != host_id:
                raise AgentHTTPError(404)
            if method == "GET" and len(parts) == 3:
                return deepcopy(receipt)
            if method == "POST" and parts[-1] == "cancel":
                if receipt["status"] not in ("queued", "running"):
                    raise AgentHTTPError(409)
                receipt.update(
                    status="cancelled", exitCode=None, finishedAt=time.time()
                )
                return deepcopy(receipt)
            if method == "GET" and parts[-1] == "logs":
                query = parse_qs(parsed.query)
                cursor = int(query.get("cursor", [0])[0])
                limit = int(query.get("limit", [65536])[0])
                output = self.runtime.outputs.get(identity, "").encode()
                if cursor > len(output):
                    raise AgentHTTPError(422)
                chunk = output[cursor : cursor + limit]
                return {
                    "commandId": identity,
                    "data": chunk.decode("utf-8", "replace"),
                    "cursor": cursor,
                    "nextCursor": cursor + len(chunk),
                    "hasMore": cursor + len(chunk) < len(output),
                    "truncated": False,
                }
        raise AgentHTTPError(404)
