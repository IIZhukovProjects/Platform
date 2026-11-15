"""Privileged bootstrap operations executed inside the installation image on the mesh."""

import json
import os
import secrets
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from platform_backend.app import create_app
from platform_backend.infrastructure.data.administration import NativeAdministration
from platform_backend.infrastructure.data.agent import AgentTasks
from platform_backend.infrastructure.database import metadata
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.secrets.models import Availability
from platform_backend.modules.vps.repository import Store
from platform_backend.modules.vps.schema import versions
from platform_backend.settings import Settings
from psycopg import sql
from sqlalchemy import URL, select

SYSTEM = Principal("service:installation", True)


def publish_database(cluster_id, password, output):
    settings = Settings.load()
    bootstrap = Store(config=settings)
    app = create_app(store=bootstrap)
    cluster = app.state.data.get(SYSTEM, "clusters", cluster_id)
    endpoint = app.state.data.get(SYSTEM, "connections", cluster.adminConnectionId)
    admin = NativeAdministration(settings.data_allowed_networks)
    credential = app.state.secrets.reveal(SYSTEM, endpoint.credentialRef)["value"]
    with admin.postgres(endpoint, credential) as connection:
        if not connection.execute(
            "SELECT 1 FROM pg_roles WHERE rolname='platform'"
        ).fetchone():
            connection.execute(
                sql.SQL("CREATE ROLE platform LOGIN PASSWORD {}").format(
                    sql.Literal(password)
                )
            )
        if not connection.execute(
            "SELECT 1 FROM pg_database WHERE datname='platform'"
        ).fetchone():
            connection.execute("CREATE DATABASE platform OWNER platform")
    addresses = [endpoint.host, *endpoint.fallbackHosts]
    url = URL.create(
        "postgresql+psycopg",
        username="platform",
        password=password,
        database="platform",
        query={
            "host": ",".join(addresses),
            "port": str(endpoint.port),
            "target_session_attrs": "read-write",
            "connect_timeout": "5",
        },
    ).render_as_string(hide_password=False)
    target = Store(config=replace(settings, database_url=url))
    # Copy the bootstrap catalog once. The live API will always use PostgreSQL.
    with bootstrap.engine.connect() as source, target.engine.begin() as destination:
        for table in metadata.sorted_tables:
            if table is versions:
                continue
            rows = source.execute(select(table)).mappings().all()
            if rows:
                destination.execute(table.insert(), [dict(row) for row in rows])
    path = Path(output)
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
    ) as stream:
        stream.write(url)


def register_reader(values):
    app = create_app()
    catalog = app.state.data
    cluster = catalog.get(SYSTEM, "clusters", values["cluster"])
    resource = catalog.get(SYSTEM, "resources", values["resource"])
    endpoint = catalog.get(SYSTEM, "connections", cluster.adminConnectionId)
    admin = NativeAdministration(Settings.load().data_allowed_networks)
    credential = app.state.secrets.reveal(SYSTEM, endpoint.credentialRef)["value"]
    password = secrets.token_hex(32)
    with admin.postgres(endpoint, credential, resource.name) as connection:
        connection.execute(
            sql.SQL("CREATE ROLE platform_reader LOGIN PASSWORD {}").format(
                sql.Literal(password)
            )
        )
        connection.execute("GRANT CONNECT ON DATABASE platform TO platform_reader")
        connection.execute("GRANT USAGE ON SCHEMA public TO platform_reader")
        connection.execute(
            "GRANT SELECT ON ALL TABLES IN SCHEMA public TO platform_reader"
        )
        connection.execute(
            "ALTER DEFAULT PRIVILEGES FOR ROLE platform IN SCHEMA public GRANT SELECT ON TABLES TO platform_reader"
        )
        connection.execute(
            "ALTER ROLE platform_reader SET default_transaction_read_only=on"
        )
    secret = app.state.secrets.create(
        SYSTEM,
        "Platform PostgreSQL browser",
        "Read-only browsing credential",
        [Availability(projectId=values["project"])],
        json.dumps({"user": "platform_reader", "password": password}),
    )
    connection = catalog.create_connection(
        SYSTEM,
        {
            "clusterId": cluster.id,
            "name": "Platform database reader",
            "purpose": "browsing-read",
            "host": endpoint.host,
            "fallbackHosts": endpoint.fallbackHosts,
            "port": endpoint.port,
            "database": resource.name,
            "tlsMode": endpoint.tlsMode,
            "credentialRef": secret.id,
        },
    )
    catalog.update(
        SYSTEM,
        "resources",
        resource.id,
        resource.revision,
        {"readConnectionId": connection.id, "platformInternal": True},
    )


def apply(vps_id, instance_id, fence, bundle, *, stop=False):
    store = Store(config=Settings.load())
    context = SimpleNamespace(
        job={"id": uuid4().hex, "generation": fence, "fence": 1},
        check=lambda: None,
    )
    AgentTasks(store).call(
        SimpleNamespace(vpsId=vps_id, instanceId=instance_id),
        "stop" if stop else "apply",
        {} if stop else {"files": bundle},
        context,
        "installation",
    )


def main():
    values = json.load(sys.stdin)
    if values["action"] == "move":
        publish_database(values["cluster"], values["password"], values["output"])
    elif values["action"] == "read-only":
        register_reader(values)
    elif values["action"] == "apply":
        apply(values["host"], values["instance"], values["fence"], values["files"])
    elif values["action"] == "stop":
        apply(values["host"], values["instance"], values["fence"], None, stop=True)
    else:
        raise ValueError("Unknown installer action")


if __name__ == "__main__":
    main()
