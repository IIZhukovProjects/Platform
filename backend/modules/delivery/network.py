"""Deterministic service endpoint/DNS planning; no I/O."""
import re

def project_records(host, project_id, compose, routes=None):
    """Stable service names resolve to the assigned host; explicit published ports remain required."""
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,48}", project_id):
        raise ValueError("Invalid project DNS label")
    records, endpoints = {}, []
    for service, specification in compose.get("services", {}).items():
        label = service.lower().replace("_", "-").replace(".", "-")
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label):
            raise ValueError("Invalid service DNS label")
        domain = f"{label}.{project_id}.apps.platform.internal"
        if domain in records:
            raise ValueError("Service names collide after DNS normalization")
        associated = [r for r in (routes or []) if r["service"] == service]
        if associated:
            for route in associated:
                if route["projectId"] != project_id:
                    raise ValueError("Ingress route project mismatch")
                name = route["hostname"]
                managed = name.endswith(".platform.internal")
                if managed:
                    records[name] = host["mesh_ip"]
                endpoints.append(
                    {
                        "service": service,
                        "domain": name,
                        "ip": host["mesh_ip"],
                        "dnsManaged": managed,
                        "routed": True,
                        "publishedPorts": [
                            {
                                "port": route.get("listenPort", 80),
                                "targetPort": route["targetPort"],
                                "protocol": "tcp",
                            }
                        ],
                    }
                )
            continue
        records[domain] = host["mesh_ip"]
        ports = []
        for port in specification.get("ports", []):
            if isinstance(port, dict):
                ports.append(
                    {
                        "port": int(port["published"]),
                        "targetPort": int(port["target"]),
                        "protocol": port.get("protocol", "tcp"),
                    }
                )
            elif isinstance(port, str):
                match = re.fullmatch(
                    r"(?:(?:\[[^]]+\]|[^:]+):)?([0-9]+):([0-9]+)(?:/(tcp|udp))?", port
                )
                if not match:
                    raise ValueError("Expected explicit published:target ports")
                ports.append(
                    {
                        "port": int(match[1]),
                        "targetPort": int(match[2]),
                        "protocol": match[3] or "tcp",
                    }
                )
            else:
                raise ValueError("Unsupported port specification")
        endpoints.append(
            {
                "service": service,
                "domain": domain,
                "ip": host["mesh_ip"],
                "publishedPorts": ports,
            }
        )
    return records, endpoints
