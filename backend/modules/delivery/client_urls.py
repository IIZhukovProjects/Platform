"""Resolve explicit references to the platform's own private service gateways."""

from urllib.parse import urlsplit, urlunsplit


def resolve_gateway_url(value, gateways):
    """Leave arbitrary URLs and credentials opaque; only replace a managed port."""
    try:
        url = urlsplit(value)
        target = gateways.get(url.hostname)
        component = url.path.lstrip("/").split("/", 1)[0]
        if (url.scheme != "http" or not target or url.port is None
                or url.username is not None or url.password is not None
                or url.query or url.fragment or component not in target["components"]):
            return value, None
        binding = f"{url.hostname}:{target['port']}"
        return urlunsplit(url._replace(netloc=binding)), binding
    except ValueError:
        return value, None


def declared_gateway_bindings(variables, gateways):
    bindings = []
    changed = False
    for values in variables.values():
        for value in values.values():
            if isinstance(value, str):
                resolved, binding = resolve_gateway_url(value, gateways)
                if binding:
                    bindings.append(binding)
                    changed |= resolved != value
    return sorted(set(bindings)), changed


def bindings_changed(bindings, gateways):
    for binding in bindings:
        hostname, port = binding.rsplit(":", 1)
        target = gateways.get(hostname)
        if not target or target["port"] != int(port):
            return True
    return False
