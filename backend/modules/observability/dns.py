"""Stable, site-specific names within the platform mesh DNS zone."""

import re

RECORDS_KEY = "observability_dns_records"


def site_dns_name(zone_id, site, config):
    label = zone_id.replace("_", "-")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,61}[a-z0-9]", label):
        raise ValueError("Invalid observability zone DNS label")
    if site not in ("primary", "recovery"):
        raise ValueError("Invalid observability site")
    domain = config.get("dns_domain", "platform.internal")
    return f"{site}.{label}.obs.{domain}"


def published_site_name(row, config):
    name = site_dns_name(row["zone_id"], row["site"], config)
    address = row["mesh_ip"]
    if (
        config.get(RECORDS_KEY, {}).get(name) == address
        and config.get("dns_records", {}).get(name) == address
    ):
        return name
    return None
