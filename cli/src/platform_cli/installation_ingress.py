"""Publish Platform and Grafana through the managed public ingress pool."""

from urllib.parse import urlsplit

from .client import ClientError
from .installation import UI_PORT
from .instance import poll


def retain_platform_replicas(api, replica_ids):
    pools = api.request("GET", "/traffic/pools")
    pool = next((row for row in pools if row["spec"]["name"] == "Platform ingress"), None)
    if pool is None:
        raise ClientError("Platform ingress pool was not found")
    spec = pool["spec"]
    backend = next(row for row in spec["backends"] if row["id"] == "platform-ui")
    wanted = [row for row in backend["replicas"] if row["vpsId"] in replica_ids]
    if {row["vpsId"] for row in wanted} != set(replica_ids):
        raise ClientError("Platform ingress does not contain the selected replicas")
    base = "/traffic/pools/" + pool["id"]
    if backend["replicas"] != wanted:
        backend["replicas"] = wanted
        api.request("PUT", base, {"revision": pool["revision"], "spec": spec})
    for node in api.request("GET", base + "/deployments"):
        api.wait({"data": {"id": node["operationId"]}}, "operations")


def configure_ingress(installation, api, hosts, project, grafana):
    topology = installation.topology
    project_id = project["id"]
    apps = api.request("GET", f"/projects/{project_id}/applications")
    app = next((app for app in apps if app["slug"] == "platform"), None)
    if app is None:
        app = api.request(
            "POST",
            f"/projects/{project_id}/applications",
            {
                "name": "Platform",
                "slug": "platform",
                "repository": {
                    "url": "https://github.com/IIZhukovProjects/Platform.git",
                    "ref": "main",
                },
                "environments": ["prod"],
            },
        )
    app_id = app["id"]
    env = next(
        env
        for env in api.request("GET", f"/applications/{app_id}/environments")
        if env["kind"] == "prod"
    )
    base = f"/applications/{app_id}/services"
    services = {item["key"]: item["id"] for item in api.request("GET", base)}
    for key, title in (("platform-ui", "Platform UI"), ("grafana", "Grafana")):
        if key not in services:
            services[key] = api.request("POST", base, {"key": key, "name": title})["id"]

    def backend(key, replicas):
        return {
            "id": key,
            "projectId": project_id,
            "applicationId": app_id,
            "environmentId": env["id"],
            "serviceId": services[key],
            "algorithm": "least_conn",
            "replicas": [
                {"id": host + "-" + key, "vpsId": host, "port": port}
                for host, port in replicas
            ],
        }

    spec = {
        "name": "Platform ingress",
        "acmeEmail": topology.acme_email,
        "nodes": [
            {"vpsId": hosts[host]["id"], "bindAddress": host}
            for host in topology.ingress
        ],
        "backends": [
            backend(
                "platform-ui",
                [(hosts[host]["id"], UI_PORT) for host in topology.replicas],
            ),
        ],
        "routes": [
            {
                "id": "platform-ui",
                "hostname": topology.domain,
                "backendPoolId": "platform-ui",
                "tls": "automatic",
            }
        ],
    }
    if topology.grafana_domain:
        grafana_port = urlsplit(grafana["grafanaUrl"]).port
        spec["backends"].append(backend("grafana", [(grafana["vpsId"], grafana_port)]))
        spec["routes"].append(
            {
                "id": "grafana",
                "hostname": topology.grafana_domain,
                "backendPoolId": "grafana",
                "tls": "automatic",
            }
        )
    old = next(
        (
            item
            for item in api.request("GET", "/traffic/pools")
            if item["spec"]["name"] == spec["name"]
        ),
        None,
    )
    if old is None:
        pool = api.request("POST", "/traffic/pools", spec)
    else:
        pool = api.request(
            "PUT",
            f"/traffic/pools/{old['id']}",
            {"revision": old["revision"], "spec": spec},
        )
    path = f"/traffic/pools/{pool['id']}"
    for node in api.request("GET", path + "/deployments"):
        api.wait({"data": {"id": node["operationId"]}}, "operations")

    def certificates_ready(state):
        if state["status"] in {"failed", "needs_attention"}:
            raise ClientError(
                "Ingress certificate issuance failed: " + str(state["error"])
            )
        return all(domain["status"] == "ready" for domain in state["domains"])

    poll(
        "TLS for Platform and Grafana",
        lambda: api.request("GET", path + "/certificates"),
        certificates_ready,
        timeout=1200,
    )
    for node in api.request("GET", path + "/deployments"):
        api.wait({"data": {"id": node["operationId"]}}, "operations")
    return pool
