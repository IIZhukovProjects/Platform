"""Ready backup examples built through the real services and synthetic workers."""

from uuid import uuid4

from platform_backend.api.data.requests import PlanRequest
from platform_backend.modules.identity.service import Principal


def install_backup_examples(app, runtime):
    actor = Principal("user_admin", True)
    catalog = app.state.data
    infra = app.state.data_infrastructure
    worker = runtime.data_infra_worker

    def complete(job):
        # Seed only synthetic IO; a failed fixture must not look successful in UI.
        for _ in range(20):
            current = infra.job(actor, job.id)
            if current.status == "succeeded":
                return
            if current.status != "queued":
                raise RuntimeError(
                    f"Mock seed failed: {current.action}: {current.error}"
                )
            worker.tick()
        raise RuntimeError("Mock seed did not finish")

    def cluster(name, kind, engine, target_ids):
        item = catalog.create_cluster(
            actor,
            {
                "name": name,
                "kind": kind,
                "engine": engine,
                "management": "managed",
                "bindings": [],
            },
        )
        placement = PlanRequest(
            vpsIds=["vps_lectify"],
            backupTargetIds=target_ids,
            cpu=0.25,
            memoryBytes=134217728,
            diskBytes=1073741824,
        )
        plan = infra.plan(actor, item.id, placement.model_dump())
        complete(infra.apply(actor, plan.id, plan.revision, plan.specHash, uuid4().hex))
        return item

    def resource(item, name, kind):
        result = catalog.create_resource(
            actor,
            item.id,
            {
                "name": name,
                "kind": kind,
                "bindings": [],
            },
        )
        complete(
            infra.request(
                actor,
                item.id,
                "provision-resource",
                {"resourceId": result.id},
                uuid4().hex,
            )
        )
        return result

    local = infra.target(
        actor,
        {
            "name": "Local VPS disk",
            "kind": "vps",
            "vpsId": "vps_lectify",
            "directory": "local-backups",
        },
    )
    remote = infra.target(
        actor,
        {
            "name": "Other VPS disk",
            "kind": "vps",
            "vpsId": "vps_hub",
            "directory": "remote-backups",
        },
    )
    storage = cluster("Demo backup S3", "s3", "garage", [local.id])
    bucket = resource(storage, "platform-backups", "s3-bucket")
    s3 = infra.target(
        actor,
        {
            "name": "S3 backup bucket",
            "kind": "s3",
            "resourceId": bucket.id,
            "prefix": "platform-backups",
        },
    )
    source = cluster(
        "Demo KV with backups", "kv", "valkey", [local.id, remote.id, s3.id]
    )
    namespace = resource(source, "sessions", "kv-namespace")
    fixture = runtime.data_worker.browser.native
    for key, value in (("session:42", "active"), ("session:81", "expired"), ("health", "ok")):
        fixture.keys[(source.id, namespace.name, key)] = {
            "type": "string", "value": value, "ttlMs": -1,
        }
    for key, body in (
        ("README.txt", b"Example objects for the S3 file browser.\n"),
        ("reports/november/summary.json", b'{"objects": 2}\n'),
    ):
        fixture.objects[(storage.id, bucket.name, key)] = {
            "body": body, "type": "application/json" if key.endswith(".json") else "text/plain",
            "etag": '"' + uuid4().hex + '"',
        }
    for item, targets in (
        (storage, [local.id]),
        (source, [local.id, remote.id, s3.id]),
    ):
        infra.set_policy(
            actor,
            item.id,
            {
                "enabled": True,
                "hour": 3,
                "timezone": "Europe/Moscow",
                "keepLast": 3,
                "targetIds": targets,
            },
        )
        complete(infra.request(actor, item.id, "backup", {}, uuid4().hex))
