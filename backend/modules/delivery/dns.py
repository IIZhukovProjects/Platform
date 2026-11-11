"""DNS ownership planning; publication is performed by the VPS worker."""
from copy import deepcopy
from .network import project_records


def plan_project_dns(config, host, project_id, compose=None, routes=None):
    config = deepcopy(config)
    if not config.get("hub_host") or not config.get("mesh_hub_ip"):
        raise ValueError("Managed DNS hub is not configured")
    owner = host["id"] + "/" + project_id
    owners = config.setdefault("dns_record_owners", {})
    records, endpoints = (
        project_records(host, project_id, compose, routes)
        if compose is not None
        else ({}, [])
    )
    for name in records:
        if name in config.get("dns_records", {}) and owners.get(name) != owner:
            raise ValueError("DNS record belongs to another project or manual owner")
    for name in list(owners):
        if owners[name] == owner:
            config.get("dns_records", {}).pop(name, None)
            del owners[name]
    owners.update({name: owner for name in records})
    return (config, records, endpoints)
