"""Synthetic database IO over real catalog, queue, permissions and encryption."""

import threading
from platform_backend.modules.data.models import Scope
from platform_backend.modules.data.service import AccessWorker
from platform_backend.modules.identity.service import Principal
from platform_backend.modules.identity.repository import IdentityRepository
from platform_backend.common.errors import DomainError


class Browser:
    def __init__(self):
        self.lock = threading.Lock()
        from .data_io import NativeFixtures

        self.native = NativeFixtures()
        self.tables = {}
        self.rows = [
            {"id": "1", "name": "Demo item"},
            {"id": "2", "name": "Second item"},
        ]

    def execute(self, connection, resource, credential, action, request, cancelled):
        with self.lock:
            if cancelled.is_set():
                raise DomainError("conflict", "Operation cancelled")
            if action.startswith(("objects.", "keys.")):
                return self.native.native(resource, action, request)
            scope = (resource.clusterId, resource.name)
            rows = self.tables.setdefault(scope, [dict(row) for row in self.rows])
            if action == "mutations":
                candidate = [dict(row) for row in rows]
                for change in request["changes"]:
                    if change["operation"] == "insert":
                        if any(
                            r["id"] == str(change["values"].get("id"))
                            for r in candidate
                        ):
                            raise DomainError("conflict", "Duplicate primary key")
                        candidate.append(
                            {k: str(v) for k, v in change["values"].items()}
                        )
                    else:
                        row = next(
                            (
                                r
                                for r in candidate
                                if all(
                                    r.get(k) == str(v) for k, v in change["key"].items()
                                )
                            ),
                            None,
                        )
                        if row is None or not all(
                            row.get(k) == str(v) for k, v in change["expected"].items()
                        ):
                            raise DomainError(
                                "conflict", "Row changed; reload before editing"
                            )
                        if change["operation"] == "delete":
                            candidate.remove(row)
                        else:
                            row.update({k: str(v) for k, v in change["values"].items()})
                self.tables[scope] = candidate
                return {"affectedRows": len(request["changes"])}
            if action == "introspect":
                return {
                    "columns": [
                        {"name": n}
                        for n in (
                            "schema",
                            "table",
                            "column",
                            "dataType",
                            "nullable",
                            "ordinal",
                        )
                    ],
                    "rows": [
                        ["public", "items", "id", "bigint", "NO", "1"],
                        ["public", "items", "name", "text", "NO", "2"],
                    ],
                    "truncated": False,
                }
            if action == "query" and request["write"]:
                raise DomainError(
                    "invalid_input",
                    "Mock arbitrary SQL writes are unsupported; use row mutations",
                )
            rows = list(rows)
            if action == "rows":
                rows = [
                    r
                    for r in rows
                    if all(r.get(k) == str(v) for k, v in request["filters"].items())
                ]
                if request.get("after"):
                    rows = [
                        r for r in rows if int(r["id"]) > int(request["after"]["id"])
                    ]
            limit = request.get("limit", 200)
            return {
                "columns": [
                    {"name": "id", "typeOid": 20},
                    {"name": "name", "typeOid": 25},
                ],
                "rows": [[r["id"], r["name"]] for r in rows[:limit]],
                "truncated": len(rows) > limit,
                "rowCount": min(len(rows), limit),
                "primaryKey": ["id"],
                "editable": True,
                "nextKey": {"id": rows[limit - 1]["id"]} if len(rows) > limit else None,
            }


def install(app, runtime):
    admin = Principal("user_admin", True)
    service = app.state.data
    cluster = service.create_cluster(
        admin,
        {
            "name": "Shared PostgreSQL",
            "kind": "postgresql",
            "engine": "postgresql",
            "management": "external",
            "description": "Synthetic database, no network IO",
            "profile": "single",
            "bindings": [Scope(projectId="lectify"), Scope(projectId="prj_empty")],
        },
    )
    for name, kind, engine in (
        ("Draft S3", "s3", "garage"),
        ("Draft KV", "kv", "valkey"),
    ):
        service.create_cluster(
            admin,
            {
                "name": name,
                "kind": kind,
                "engine": engine,
                "management": "managed",
                "bindings": [Scope(projectId="lectify")],
            },
        )
    secret = app.state.secrets.create(
        admin,
        "Demo PostgreSQL credential",
        "Synthetic",
        [],
        '{"user":"mock_reader","password":"mock-password"}',
    )
    connections = []
    for purpose in ("browsing-read", "browsing-write"):
        connections.append(
            service.create_connection(
                admin,
                {
                    "clusterId": cluster.id,
                    "name": purpose,
                    "purpose": purpose,
                    "host": "mock-postgres",
                    "port": 5432,
                    "database": "demo",
                    "tlsMode": "verify-full",
                    "credentialRef": secret.id,
                },
            )
        )
    resource = service.create_resource(
        admin,
        cluster.id,
        {
            "name": "demo",
            "kind": "postgresql-database",
            "readConnectionId": connections[0].id,
            "writeConnectionId": connections[1].id,
            "bindings": [Scope(projectId="lectify")],
        },
    )
    runtime.data_resource_id = resource.id
    browser = Browser()
    runtime.data_worker = AccessWorker(
        service,
        IdentityRepository(runtime.store.engine).principal,
        lambda id: app.state.secrets.reveal(Principal("service:mock-data", True), id)[
            "value"
        ],
        browser,
    )
    from platform_backend.modules.data.service import InfrastructureWorker
    from platform_backend.infrastructure.data.provisioning import ClusterProvisioner
    from platform_backend.infrastructure.data.backups import BackupManager
    from .data_io import (
        Agents,
        Administration,
        Boto,
        LogicalFixture,
        RedisFixtureClient,
    )

    provisioner = ClusterProvisioner(
        app.state.data_infrastructure,
        app.state.secrets,
        "10.77.0.0/16",
        agents=Agents(
            runtime.directory.name + "/data-fixtures", browser.native, browser
        ),
    )
    provisioner.admin = Administration(browser.native)
    provisioner.health = __import__("types").SimpleNamespace(
        browser=browser,
        inspect=lambda cluster, nodes, connection, credential: {
            "healthy": True,
            "nodes": {
                n.id: {
                    "healthy": True,
                    "observedRole": "primary" if i == 0 else "replica",
                }
                for i, n in enumerate(nodes)
            },
        },
    )
    backups = BackupManager(provisioner, "10.77.0.0/16")
    backups.s3 = __import__("types").SimpleNamespace(
        client=lambda connection, credential: Boto(browser.native, connection.clusterId)
    )
    backups.storage.backends["s3"].browser = backups.s3
    backups.logical = LogicalFixture(browser)
    backups.logical_kv.browser = __import__("types").SimpleNamespace(
        client=lambda connection, credential: RedisFixtureClient(
            browser.native, connection.clusterId
        )
    )
    runtime.data_infra_worker = InfrastructureWorker(
        app.state.data_infrastructure,
        IdentityRepository(runtime.store.engine).principal,
        provisioner,
        backups,
    )

    from .data_seed import install_backup_examples

    install_backup_examples(app, runtime)
