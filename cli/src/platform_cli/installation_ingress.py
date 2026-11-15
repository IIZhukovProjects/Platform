"""Publish Platform and Grafana through the managed public ingress pool."""

from urllib.parse import urlsplit

from .client import ClientError
from .installation import CONTROL_PORT, UI_PORT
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
    if topology.s3_domain:
        service = services.get("platform-public-s3")
        if service is None:
            services["platform-public-s3"] = api.request("POST", base, {
                "key": "platform-public-s3", "name": "Public S3",
            })["id"]
        spec["backends"].append(backend(
            "platform-public-s3", [(hosts[host]["id"], CONTROL_PORT) for host in topology.replicas],
        ))
        spec["routes"].append({
            "id": "platform-public-s3", "hostname": topology.s3_domain,
            "pathPrefix": "/", "backendPoolId": "platform-public-s3", "tls": "automatic",
        })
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
    wait_for_routes(api, pool["id"])
    return pool


def configure_public_s3(api, topology, hosts):
    pool = next((item for item in api.request("GET", "/traffic/pools")
                 if item["spec"]["name"] == "Platform ingress"), None)
    if pool is None:
        raise ClientError("Platform ingress pool was not found")
    spec = pool["spec"]
    existing = next((item for item in spec["backends"] if item["id"] == "platform-ui"), None)
    if existing is None:
        raise ClientError("Platform UI backend was not found")
    if any(item["hostname"] == topology.s3_domain and item["id"] != "platform-public-s3"
           for item in spec["routes"]):
        raise ClientError("The requested S3 domain already has an ingress route")
    service_base = f"/applications/{existing['applicationId']}/services"
    service = next((item for item in api.request("GET", service_base)
                    if item["key"] == "platform-public-s3"), None)
    if service is None:
        service = api.request("POST", service_base, {"key": "platform-public-s3", "name": "Public S3"})
    backend = {
        **{key: existing[key] for key in ("projectId", "applicationId", "environmentId")},
        "id": "platform-public-s3", "serviceId": service["id"], "algorithm": "least_conn",
        "replicas": [
            {"id": hosts[host]["id"] + "-platform-public-s3", "vpsId": hosts[host]["id"],
             "port": CONTROL_PORT, "state": "ready", "weight": 1}
            for host in topology.replicas
        ],
    }
    route = {"id": "platform-public-s3", "hostname": topology.s3_domain, "backendPoolId": backend["id"],
             "pathPrefix": "/", "tls": "automatic"}
    changed = False
    for key, item in (("backends", backend), ("routes", route)):
        previous = next((row for row in spec[key] if row["id"] == item["id"]), None)
        if previous != item:
            spec[key] = [row for row in spec[key] if row["id"] != item["id"]] + [item]
            changed = True
    path = f"/traffic/pools/{pool['id']}"
    # Pool revision protects any routes installed concurrently by app delivery.
    if changed:
        pool = api.request("PUT", path, {"revision": pool["revision"], "spec": spec})
    wait_for_routes(api, pool["id"], domain=topology.s3_domain)
    return pool


def wait_for_routes(api, pool_id, domain=None):
    path = f"/traffic/pools/{pool_id}"
    for node in api.request("GET", path + "/deployments"):
        api.wait({"data": {"id": node["operationId"]}}, "operations")

    def certificates_ready(state):
        targets = [item for item in state["domains"] if not domain or item["hostname"] == domain]
        if state["status"] in {"failed", "needs_attention"} and (not domain or any(
            item["status"] != "ready" for item in targets
        )):
            raise ClientError(
                "Ingress certificate issuance failed: " + str(state["error"])
            )
        return bool(targets) and all(item["status"] == "ready" for item in targets)

    poll(
        "Public ingress TLS",
        lambda: api.request("GET", path + "/certificates"),
        certificates_ready,
        timeout=1200,
    )
    for node in api.request("GET", path + "/deployments"):
        api.wait({"data": {"id": node["operationId"]}}, "operations")
