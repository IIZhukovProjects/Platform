"""Publish planned project DNS through the VPS worker configuration executor."""
from platform_backend.modules.delivery.service import plan_project_dns
from .bootstrap import publish_project_dns


def update_project_dns(
    store, host, project_id, compose=None, routes=None, operation_id=None
):
    config, records, endpoints = plan_project_dns(
        store.network(), host, project_id, compose, routes
    )
    config["state_dir"] = str(store.state_dir)
    if operation_id:
        config["_operation_id"] = operation_id
    updated = publish_project_dns(config, records, store=store)
    store.save_network(updated)
    return endpoints
