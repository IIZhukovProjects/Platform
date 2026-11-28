"""Translate the pinned codegen build result into a versioned platform manifest."""


def export_manifest(root, build_result, images):
    # Imported from the exact wheel installed for this build.
    from platform_codegen.configuration.dynamic import load_dynamic_config
    from platform_codegen.configuration.environment import service_documents
    from platform_codegen.configuration.platform_schema import platform_schema
    from platform_codegen.generation.apps import app_documents
    from platform_codegen.infrastructure.loader import read

    application, services = service_documents(root)
    apps = app_documents(root)
    requirements = build_result["requirements"]
    components = {}
    for item in build_result["services"]:
        key = item["service"]
        kind = item.get("kind", "service")
        path, source = (apps if kind == "app" else services)[key]
        required = requirements["services"].get(key, {}) if kind == "service" else {}
        dependencies = dict(required.get("resources", {}))
        telemetry = dependencies.pop("observability", None)
        config = load_dynamic_config(root, source, path) if kind == "service" else {}
        clients = source.get("clients", [])
        if kind == "app":
            clients = [
                route["service"] for route in source["server"]["nginx"].get("proxy", [])
            ]
        if "http" not in item["ports"] or "grpc" in item["ports"]:
            raise ValueError("The delivery runner currently supports HTTP workloads")
        components[key] = {
            "key": key,
            "kind": kind,
            "manifestPath": path,
            "image": images[key],
            "httpPort": item["ports"]["http"],
            "readiness": item["health"]["readiness"],
            "clients": {
                client.upper().replace("-", "_") + "_URL": client for client in clients
            },
            "egress": required.get("egress", {}),
            "resources": dependencies,
            "observability": telemetry,
            "initialize": required.get("initialize"),
            "schema": platform_schema(config) if config else None,
        }

    environments = {}
    for name, spec in requirements["deployment"].items():
        if name not in {"test", "prod"}:
            continue
        env = read(root, application["environments"][name])["environment"]
        if env["runtime"] != "platform":
            raise ValueError("A release can only deploy platform environments")
        variables = {}
        for key, item in components.items():
            group = "apps" if item["kind"] == "app" else "services"
            overrides = (env.get(group) or {}).get(key, {}).get("environment", {})
            values = {**(env.get("environment") or {}), **overrides}
            variables[key] = {
                field: str(value).lower()
                if isinstance(value, bool)
                else str(value)
                if not isinstance(value, dict)
                else value
                for field, value in values.items()
            }
        environments[name] = {
            **spec,
            "variables": variables,
            "ingress": requirements["ingress"].get(name, []),
        }
    return {
        "apiVersion": requirements["apiVersion"],
        "components": components,
        "environments": environments,
        "resources": requirements["resources"],
    }
