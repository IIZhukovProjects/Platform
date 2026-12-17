"""One resumable domain step per tick; child workers keep their own queues."""

import json
import threading
import time
from uuid import uuid4

from sqlalchemy import delete, select, update
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.execution import guarded, LeaseLost
from platform_backend.modules.identity.permissions import Principal
from . import migration_state as state
from .migration_authority import migration_scope, require_parent
from .migration_inventory import inventory
from .migration_providers import MigrationProviders
from .migrations import require_operator
from .repository import audit, hosts


class MigrationWorker:
    def __init__(self, app, store):
        self.app, self.store = app, store
        self.records = state.MigrationRecords(store.engine)
        self.providers = MigrationProviders(
            app,
            store,
            checkpoint=lambda value: self.records.persist(
                value["id"], self.owner, value
            ),
        )
        self.owner = uuid4().hex

    def actor(self, row):
        if row["actor"] == "service:control" and row["session"] is None:
            return Principal("service:control", True)
        identity = self.app.state.identity.repository
        actor = identity.principal(row["actor"])
        session = identity.one("sessions", id=row["session"])
        now = time.time()
        if (
            not session
            or session["user_id"] != actor.user_id
            or session["revoked"]
            or session["expires_at"] <= now
        ):
            raise DomainError(
                "forbidden", "Migration owner session is no longer active"
            )
        if now - session["last_seen_at"] > self.store.config.session_idle_seconds:
            raise DomainError("forbidden", "Migration owner session expired")
        require_operator(actor)
        return actor

    def source_inventory(self, source, *, plan=None, operation=None):
        from .migration_native import add_native
        from platform_backend.modules.delivery.repository import environments

        native = self.app.state.vps_migrations.native_reader(
            self.store, self.store.host(source)
        )
        with self.store.engine.connect() as connection:
            catalog = inventory(self.store, source, connection)
            states = [
                json.loads(raw)
                for raw in connection.scalars(select(environments.c.payload))
            ]
        from copy import deepcopy

        retained_sources = {}
        if (
            plan is not None
            and operation is not None
            and operation["status"] == "running"
        ):
            for item, step in zip(plan["items"], operation["steps"], strict=True):
                if item["id"] != step["id"] or item["kind"] not in (
                    "observability",
                    "monitoring",
                    "observability-collector",
                    "observability-host-monitoring",
                ):
                    continue
                snapshot = step.get("snapshot") or {}
                identity = snapshot.get("sourceInstanceId")
                if identity not in item["payload"].get("sourceNativeInstanceIds", []):
                    continue
                for container in snapshot.get("sourceContainers", []):
                    retained_sources[container["id"]] = identity
        return catalog, add_native(
            deepcopy(catalog), native, states, retained_sources=retained_sources
        )

    def tick(self):
        row = self.records.claim(self.owner)
        if row is None:
            return False
        operation = json.loads(row["payload"])
        operation["status"] = "running"
        stop, lost = threading.Event(), threading.Event()

        def heartbeat():
            while not stop.wait(10):
                try:
                    if not self.records.heartbeat(row["id"], self.owner):
                        lost.set()
                        return
                except Exception:
                    lost.set()
                    return

        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            actor = self.actor(row)
            with self.store.engine.connect() as connection:
                plan = require_parent(
                    connection, row["id"], row["source"], row["target"]
                )
            if operation["pipeline"] == "infrastructure":
                _, native_snapshot = self.source_inventory(
                    row["source"], plan=plan, operation=operation
                )
                remaining = native_snapshot["workloads"]
                if remaining:
                    raise DomainError(
                        "conflict",
                        "Infrastructure migration requires an empty workload inventory",
                    )
            index = next(
                (
                    i
                    for i, step in enumerate(operation["steps"])
                    if step["status"] != "succeeded"
                ),
                None,
            )
            if index is None:
                self.complete(operation)
                return True
            step = operation["steps"][index]
            step["status"] = "running"
            execution = MigrationExecution(self, row["id"], lost)
            with migration_scope(row["id"]), guarded(execution):
                execution.check()
                complete = self.providers.advance(
                    actor, plan["items"][index], operation, step
                )
            if lost.is_set():
                return True
            if complete:
                step.update(status="succeeded", finishedAt=time.time())
                step.pop("message", None)
            self.records.checkpoint(row["id"], self.owner, operation)
        except LeaseLost:
            return True
        except Exception as error:
            if not lost.is_set():
                operation.update(
                    status="failed",
                    canDetach=False,
                    error=str(error)
                    if isinstance(error, DomainError)
                    else "Migration step failed; source data retained",
                )
                for step in operation["steps"]:
                    if step["status"] == "running":
                        step.update(status="failed", message=operation["error"])
                self.records.checkpoint(row["id"], self.owner, operation)
        finally:
            stop.set()
            thread.join(timeout=1)
        return True

    def complete(self, operation):
        source = operation["sourceVpsId"]
        current, snapshot = self.source_inventory(source)
        with state.transaction(self.store.engine) as connection:
            require_parent(
                connection, operation["id"], source, operation["targetVpsId"]
            )
            if inventory(self.store, source, connection) != current:
                raise DomainError(
                    "conflict", "Source inventory changed during native verification"
                )
        remaining = snapshot[operation["pipeline"]]
        if remaining:
            raise DomainError(
                "conflict",
                "Source still has managed or unowned consumers: "
                + ", ".join(i["id"] for i in remaining),
            )
        can_detach = False
        from .detachment import read_inventory, require_no_consumers

        try:
            require_no_consumers(self.store, source, migration_id=operation["id"])
            read_inventory(self.store, self.store.host(source))
            can_detach = not any(snapshot.values())
        except DomainError as error:
            if error.code == "upstream_unavailable":
                raise
        operation.update(
            status="succeeded",
            finishedAt=time.time(),
            canDetach=can_detach,
            remainingSourceConsumers=[
                i["id"] for values in snapshot.values() for i in values
            ],
        )
        with state.transaction(self.store.engine) as connection:
            row, _ = state.load(connection, state.operations, operation["id"])
            if row["owner"] != self.owner or row["lease"] < time.time():
                raise DomainError("conflict", "Migration coordinator lease lost")
            if inventory(self.store, source, connection) != current:
                raise DomainError(
                    "conflict", "Source inventory changed before completion"
                )
            connection.execute(
                update(state.operations)
                .where(state.operations.c.id == operation["id"])
                .values(
                    payload=json.dumps(operation),
                    status="succeeded",
                    owner=None,
                    lease=0,
                )
            )
            # Keep source drained; release target capacity only after cutover.
            for row in connection.execute(
                select(hosts)
                .where(hosts.c.id.in_((source, operation["targetVpsId"])))
                .order_by(hosts.c.id)
                .with_for_update()
            ).mappings():
                public = json.loads(row["public"])
                if public.get("migrationId") == operation["id"]:
                    public.pop("migrationId")
                    public["revision"] = public.get("revision", 1) + 1
                    connection.execute(
                        update(hosts)
                        .where(hosts.c.id == row["id"])
                        .values(public=json.dumps(public))
                    )
            connection.execute(
                delete(state.locks).where(state.locks.c.operation == operation["id"])
            )
            connection.execute(
                delete(state.resources).where(
                    state.resources.c.operation == operation["id"]
                )
            )
            audit(
                self.store,
                source,
                "vps.migration.completed",
                operation_id=operation["id"],
                details={
                    "canDetach": can_detach,
                    "targetVpsId": operation["targetVpsId"],
                },
                connection=connection,
            )


class MigrationExecution:
    def __init__(self, worker, identity, lost):
        self.worker, self.identity, self.lost = worker, identity, lost

    def check(self, connection=None):
        from contextlib import nullcontext

        with (
            nullcontext(connection)
            if connection is not None
            else self.worker.store.engine.connect()
        ) as current:
            row = (
                current.execute(
                    select(state.operations)
                    .where(state.operations.c.id == self.identity)
                    .with_for_update()
                )
                .mappings()
                .first()
            )
            if (
                self.lost.is_set()
                or row is None
                or row["owner"] != self.worker.owner
                or row["lease"] < time.time()
                or row["status"] != "running"
            ):
                raise LeaseLost("Migration coordinator lease lost")
