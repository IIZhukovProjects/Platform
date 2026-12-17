"""Typed calls to the existing VPS-agent, with durable task IDs and fencing."""

import base64
import hashlib
import json
import time
import httpx
from platform_backend.infrastructure import traced_http
from platform_backend.modules.vps.service import agent_client, require_host
from platform_backend.common.errors import AgentApplyFailed, DomainError


class AgentTaskFailure(DomainError):
    def __init__(self, code):
        self.error_code = code
        super().__init__("unavailable", "Agent public proxy task failed: " + code)


class TerminalAgentTaskFailed(DomainError):
    """The agent persisted a terminal failed receipt; a new action attempt is safe."""


class AgentTasks:
    def __init__(self, store):
        self.store = store

    def client(self, vps):
        return agent_client(self.store, require_host(self.store, vps))

    def call(self, node, action, payload, context, step, *, feature=None):
        context.check()
        if feature is None:
            required = ()
        elif isinstance(feature, str):
            required = (feature,)
        elif (isinstance(feature, (tuple, frozenset)) and len(feature) <= 16
              and all(isinstance(item, str) and item for item in feature)):
            required = tuple(sorted(set(feature)))
        else:
            raise ValueError('Agent features require a string or a finite tuple/frozenset of strings')
        registry = None
        if action == 'apply':
            from platform_backend.infrastructure.registry import bundle_registry
            registry = bundle_registry(getattr(self.store, 'config', None), payload)
            if registry is not None:
                payload = {**payload, 'registry': registry}
        identity = (
            "dt_"
            + hashlib.sha256(
                (
                    context.job["id"]
                    + step
                    + node.instanceId
                    + str(context.job["fence"])
                ).encode()
            ).hexdigest()[:48]
        )
        request = {
            "taskId": identity,
            "instanceId": node.instanceId,
            "fence": context.job["generation"] * 1000000 + context.job["fence"],
            "action": action,
            "payload": json.dumps(payload),
        }
        client = self.client(node.vpsId)

        def send(method, path, *body):
            for delay in (1, 2, 4, None):
                context.check()
                try:
                    return client.request(method, path, *body)
                except httpx.TransportError:
                    if delay is None:
                        raise
                    time.sleep(delay)

        try:
            try:
                capabilities = send("GET", "/v1/data/capabilities")
            except Exception as exc:
                if getattr(exc, "status_code", None) == 404:
                    raise DomainError(
                        "unavailable",
                        "Upgrade the existing VPS-agent: data API v1 is required",
                    ) from None
                raise
            if capabilities.get("version") != 1:
                raise DomainError(
                    "unavailable", "Unsupported VPS-agent data API version"
                )
            missing = set(required) - set(capabilities.get("features", ()))
            if missing:
                raise DomainError(
                    "unavailable", "Upgrade the VPS agent to enable " + ', '.join(sorted(missing))
                )
            if registry is not None and 'bundle-registry-pull-v1' not in capabilities.get('features', ()):
                raise DomainError('unavailable', 'Upgrade the VPS agent to enable bundle-registry-pull-v1')
            data = send("POST", "/v1/data/tasks", request)
            deadline = time.monotonic() + 7200
            while data["status"] in ("queued", "running"):
                context.check()
                if time.monotonic() > deadline:
                    raise DomainError(
                        "unavailable", "Agent data task timed out; inspect before retry"
                    )
                time.sleep(1 if "delivery-v1" in required else 0.3)
                data = send("GET", "/v1/data/tasks/" + identity)
            if data["status"] != "succeeded":
                if action == "apply" and step == "apply" and data["status"] == "failed":
                    raise AgentApplyFailed("unavailable", "Agent apply failed (" + identity + ")")
                code = (data.get("result") or {}).get("errorCode")
                if code in {
                    "PUBLIC_PROXY_CONFIG_INVALID",
                    "PUBLIC_PROXY_ACME_FAILED",
                    "PUBLIC_PROXY_APPLY_FAILED",
                }:
                    raise AgentTaskFailure(code)
                failure = TerminalAgentTaskFailed if action.startswith("delivery-") and data["status"] == "failed" else DomainError
                raise failure(
                    "unavailable",
                    "Agent task did not succeed: " + action + " (" + identity + ")",
                )
            return data["result"]
        finally:
            client.close()

    def _http(self, vps):
        host = require_host(self.store, vps)
        public = json.loads(host["public"])
        token = self.store.decrypt(host["credential"])["agent_token"]
        return traced_http.Client(
            base_url=public["agentUrl"],
            headers={"Authorization": "Bearer " + token},
            timeout=60,
            trust_env=False,
            follow_redirects=False,
        )

    def require_write_authority(self, target):
        from platform_backend.modules.vps.migration_authority import require_scheduling_authority
        host = require_host(self.store, target.vpsId)
        require_scheduling_authority(host)

    def upload(self, target, backup, index, data, restore=False):
        self.require_write_authority(target)
        prefix = (
            "/v1/data/restore-inputs/" + backup
            if restore
            else "/v1/data/artifacts/" + target.directory + "/" + backup
        )
        with self._http(target.vpsId) as client:
            response = client.put(
                prefix + "/chunks/" + str(index),
                json={
                    "contentBase64": base64.b64encode(data).decode(),
                    "sha256": hashlib.sha256(data).hexdigest(),
                },
            )
            response.raise_for_status()

    def publish(self, target, backup, chunks, restore=False):
        self.require_write_authority(target)
        path = (
            "/v1/data/restore-inputs/" + backup
            if restore
            else "/v1/data/artifacts/" + target.directory + "/" + backup
        )
        with self._http(target.vpsId) as client:
            response = client.post(path + "/publish", json={"chunks": chunks})
            response.raise_for_status()

    def repository_inventory(self, target):
        client = self.client(target.vpsId)
        try:
            value = client.request("GET", "/v1/data/artifacts/" + target.directory)
            if value.get("version") != 1 or not isinstance(value.get("artifacts"), list) or not isinstance(value.get("incomplete"), list):
                raise DomainError("unavailable", "Incomplete backup repository inventory")
            return value
        finally:
            client.close()

    def read(self, target, backup, index):
        with self._http(target.vpsId) as client:
            response = client.get(
                f"/v1/data/artifacts/{target.directory}/{backup}/chunks/{index}"
            )
            response.raise_for_status()
            if len(response.content) > 4 * 1024 * 1024 + 64:
                raise DomainError("unavailable", "Backup chunk exceeds size limit")
            return response.content

    def remove(self, target, backup):
        self.require_write_authority(target)
        with self._http(target.vpsId) as client:
            response = client.delete(f"/v1/data/artifacts/{target.directory}/{backup}")
            response.raise_for_status()

    def export(self, node, snapshot):
        with self._http(node.vpsId) as client:
            with client.stream("GET", "/v1/data/exports/" + snapshot) as response:
                response.raise_for_status()
                yield from response.iter_bytes(4 * 1024 * 1024)
