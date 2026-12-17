"""Exact endpoint rebasing of frozen runtime values, without revealing them."""

from urllib.parse import quote, unquote, urlsplit


def authority(value, rules):
    try:
        parsed = urlsplit(value)
        endpoint = (parsed.hostname, parsed.port)
    except ValueError:
        raise ValueError("Invalid frozen runtime endpoint") from None
    if not parsed.scheme or not parsed.netloc:
        raise ValueError("Frozen runtime endpoint must be a URL")
    for rule in rules:
        old, new = rule["old"], rule["new"]
        if endpoint == (new["host"], new["port"]):
            return value
        if endpoint != (old["host"], old["port"]):
            continue
        # Keep raw credentials, percent escapes, path, query and fragment intact.
        prefix = parsed.netloc.rpartition("@")[0] + "@" if "@" in parsed.netloc else ""
        host = new["host"]
        if ":" in host:
            host = "[" + host + "]"
        start = value.find("://") + 3
        if start < 3 or value[start : start + len(parsed.netloc)] != parsed.netloc:
            raise ValueError("Invalid frozen URL authority")
        return (
            value[:start]
            + prefix
            + host
            + ":"
            + str(new["port"])
            + value[start + len(parsed.netloc) :]
        )
    raise ValueError("Frozen endpoint does not match approved migration authority")


def rebase(values, request):
    result = []
    source, target = request["sourceVpsId"], request["targetVpsId"]
    for raw in values:
        name, sep, value = raw.partition("=")
        if not sep:
            raise ValueError("Invalid frozen environment")
        rules = request.get("variables", {}).get(name)
        if rules:
            value = authority(value, rules)
        if name == "OTEL_RESOURCE_ATTRIBUTES":
            parts = []
            for attribute in value.split(","):
                key, equal, encoded = attribute.partition("=")
                decoded = unquote(encoded)
                if key in {
                    "platform.vps.id",
                    "platform.host.id",
                    "host.id",
                    "host.name",
                }:
                    if decoded == source:
                        encoded = quote(target, safe="")
                    elif decoded == request["sourceIp"]:
                        encoded = quote(request["targetIp"], safe="")
                parts.append(key + equal + encoded)
            value = ",".join(parts)
        if (
            name.startswith("OTEL_EXPORTER_OTLP")
            and name.endswith("ENDPOINT")
            and not rules
        ):
            try:
                if (
                    request["sourceIp"] != request["targetIp"]
                    and urlsplit(value).hostname == request["sourceIp"]
                ):
                    raise ValueError(
                        "Source telemetry relay requires an approved endpoint migration"
                    )
            except ValueError:
                raise ValueError("Source telemetry endpoint requires review") from None
        result.append(name + "=" + value)
    return result
