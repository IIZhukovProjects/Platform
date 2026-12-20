"""Transactional initial schema upgrades, safe across concurrent API/worker startups."""

import time
from sqlalchemy import Table, Column, Integer, Float, select, insert
from platform_backend.infrastructure.database import metadata
from sqlalchemy import inspect, text

versions = Table(
    "platform_schema_migrations",
    metadata,
    Column("version", Integer, primary_key=True),
    Column("applied_at", Float, nullable=False),
)


def initialize(engine):
    with engine.begin() as connection:
        if engine.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        if engine.dialect.name == "postgresql":
            connection.exec_driver_sql("SELECT pg_advisory_xact_lock(721406)")
        from importlib import import_module

        import_module("platform_backend.modules.identity.repository")
        import_module("platform_backend.modules.identity.grafana")
        import_module("platform_backend.modules.identity.oidc")
        import_module("platform_backend.modules.network.repository")
        import_module("platform_backend.modules.network.egress_repository")
        import_module("platform_backend.modules.network.transport_credentials")
        import_module("platform_backend.modules.network.transport_delivery")
        import_module("platform_backend.modules.network.relay_credentials")
        import_module("platform_backend.modules.network.relay_delivery")
        import_module("platform_backend.modules.network.wg_forward_delivery")
        import_module("platform_backend.modules.projects.repository")
        import_module("platform_backend.modules.secrets.repository")
        import_module("platform_backend.modules.data.repository")
        import_module("platform_backend.modules.data.infra_repository")
        import_module("platform_backend.modules.vps.state_repository")
        import_module("platform_backend.modules.vps.control_routes")
        import_module("platform_backend.modules.vps.control_delivery")
        import_module("platform_backend.modules.vps.probes")

        import_module("platform_backend.modules.observability.repository")
        import_module("platform_backend.modules.observability.host_relay_repository")

        import_module("platform_backend.modules.observability.backup_schedule")
        import_module("platform_backend.modules.observability.alert_repository")
        import_module("platform_backend.modules.traffic.repository")
        import_module("platform_backend.modules.documentation.repository")
        import_module("platform_backend.modules.dynamic_config.repository")
        import_module("platform_backend.modules.delivery.repository")
        import_module("platform_backend.modules.delivery.step_logs")
        import_module("platform_backend.modules.delivery.suspension")
        import_module("platform_backend.modules.delivery.project_lifecycle")
        import_module("platform_backend.modules.vps.migration_state")
        from platform_backend.infrastructure.trace_jobs import contexts

        from platform_backend.modules.observability.personal_notifications import TABLES as notification_tables
        versions.create(connection, checkfirst=True)
        existing = set(connection.execute(select(versions.c.version)).scalars())
        if not existing:
            metadata.create_all(connection)
        for version in range(1, 49):
            if version not in existing:
                if version == 48:
                    from platform_backend.modules.delivery.project_lifecycle import batches
                    batches.create(connection, checkfirst=True)
                if version == 47:
                    from .migration_state import TABLES as migration_tables
                    metadata.create_all(connection, tables=migration_tables)
                if version == 46:
                    from platform_backend.modules.delivery.suspension import suspension_plans
                    suspension_plans.create(connection, checkfirst=True)
                    for index in suspension_plans.indexes:
                        index.create(connection, checkfirst=True)
                if version == 45:
                    from platform_backend.modules.delivery.step_logs import logs
                    logs.create(connection, checkfirst=True)
                    for index in logs.indexes:
                        index.create(connection, checkfirst=True)
                if version == 44:
                    from platform_backend.modules.dynamic_config.repository import deletion_archive
                    metadata.create_all(connection, tables=[*notification_tables, deletion_archive])
                if version == 43:
                    from platform_backend.modules.identity.security_cache import install_security_epoch
                    install_security_epoch(connection)
                if version == 42:
                    from platform_backend.modules.observability.repository import metric_widgets
                    metric_widgets.create(connection, checkfirst=True)
                if version == 41:
                    from platform_backend.modules.observability.host_relay_repository import relays
                    relays.create(connection, checkfirst=True)
                if version == 40:
                    from .repository import jobs_created_index
                    schema = connection.get_execution_options().get('schema_translate_map', {}).get(None)
                    if inspect(connection).has_table(jobs_created_index.table.name, schema=schema):
                        jobs_created_index.create(connection, checkfirst=True)
                if version == 39:
                    from platform_backend.modules.observability.monitoring_repository import monitoring
                    monitoring.create(connection, checkfirst=True)
                if version == 38:
                    from platform_backend.modules.network.wg_forward_delivery import policies,intents
                    metadata.create_all(connection,tables=[policies,intents])
                if version == 37:
                    from platform_backend.modules.network.relay_delivery import intents,probes
                    metadata.create_all(connection,tables=[intents,probes])
                if version == 36:
                    from platform_backend.modules.secrets.protected_credentials import internal_credentials,backfill_internet_signing
                    from platform_backend.modules.network.relay_credentials import authorities,certificates
                    metadata.create_all(connection,tables=[internal_credentials,authorities,certificates])
                    backfill_internet_signing(connection)
                if version == 35:
                    from platform_backend.modules.network.transport_delivery import batches, probes
                    metadata.create_all(connection,tables=[batches,probes])
                if version == 34:
                    from platform_backend.modules.network.transport_credentials import host_credentials, link_credentials, deliveries
                    metadata.create_all(connection, tables=[host_credentials, link_credentials, deliveries])
                if version == 33:
                    from platform_backend.modules.vps.control_delivery import deliveries
                    deliveries.create(connection,checkfirst=True)
                if version == 32:
                    from platform_backend.modules.vps.control_routes import pools, routes
                    metadata.create_all(connection,tables=[pools,routes])
                if version == 31:
                    from platform_backend.modules.network.egress_repository import node_dispatches
                    node_dispatches.create(connection, checkfirst=True)
                if version == 30:
                    from platform_backend.modules.network.egress_repository import transport_space, transport_links
                    metadata.create_all(connection, tables=[transport_space, transport_links])
                if version == 29:
                    schema = connection.get_execution_options().get("schema_translate_map", {}).get(None)
                    prefix = (connection.dialect.identifier_preparer.quote_schema(schema) + ".") if schema else ""
                    name = prefix + "observability_workload_identities"
                    if connection.dialect.name == "postgresql":
                        connection.exec_driver_sql(f"ALTER TABLE {name} ALTER COLUMN zone_id DROP NOT NULL")
                    elif connection.dialect.name == "sqlite":
                        columns = {c["name"]: c for c in inspect(connection).get_columns("observability_workload_identities")}
                        if not columns["zone_id"]["nullable"]:
                            connection.exec_driver_sql("CREATE TABLE runtime_identities_next ("
                                "id VARCHAR PRIMARY KEY NOT NULL, project_id VARCHAR NOT NULL, "
                                "application_id VARCHAR NOT NULL, environment_id VARCHAR NOT NULL, "
                                "service_id VARCHAR NOT NULL, zone_id VARCHAR REFERENCES observability_zones(id), "
                                "secret_hash VARCHAR NOT NULL, revoked INTEGER DEFAULT 0 NOT NULL)")
                            connection.exec_driver_sql("INSERT INTO runtime_identities_next "
                                "SELECT id,project_id,application_id,environment_id,service_id,zone_id,secret_hash,revoked "
                                "FROM observability_workload_identities")
                            connection.exec_driver_sql("DROP TABLE observability_workload_identities")
                            connection.exec_driver_sql("ALTER TABLE runtime_identities_next RENAME TO observability_workload_identities")
                            connection.exec_driver_sql("CREATE INDEX ix_observability_workload_identities_project_id "
                                "ON observability_workload_identities(project_id)")
                if version == 28:
                    from platform_backend.modules.network.egress_repository import retirements

                    retirements.create(connection, checkfirst=True)
                if version == 27:
                    from platform_backend.modules.network.egress_repository import TABLES as egress_tables

                    metadata.create_all(connection, tables=egress_tables)
                if version == 26:
                    from platform_backend.modules.observability.alert_repository import TABLES as alert_tables

                    metadata.create_all(connection, tables=alert_tables)
                if version == 25:
                    from platform_backend.modules.identity.oidc import TABLES as oidc_tables

                    metadata.create_all(connection, tables=oidc_tables)
                if version == 24:
                    contexts.create(connection, checkfirst=True)
                if version == 23:
                    from platform_backend.modules.vps.probes import probes

                    probes.create(connection, checkfirst=True)
                if version == 22:
                    from platform_backend.modules.identity.grafana import codes

                    codes.create(connection, checkfirst=True)
                if version == 21:
                    from platform_backend.modules.delivery.repository import TABLES as delivery_tables

                    metadata.create_all(connection, tables=delivery_tables)
                if version == 20:
                    from platform_backend.modules.dynamic_config.repository import TABLES as config_tables

                    metadata.create_all(connection, tables=config_tables)
                if version == 19:
                    from platform_backend.modules.documentation.repository import TABLES as documentation_tables
                    for table in documentation_tables:
                        table.create(connection, checkfirst=True)
                if version == 18:
                    from platform_backend.modules.traffic.repository import pools, nodes, certificates, certificate_runs, references
                    for table in (pools, nodes, certificates, certificate_runs, references):
                        table.create(connection, checkfirst=True)
                if version == 17:
                    from platform_backend.modules.observability.repository import workload_identities

                    workload_identities.create(connection, checkfirst=True)
                if version == 16:
                    from platform_backend.modules.observability.repository import collectors

                    collectors.create(connection, checkfirst=True)
                if version == 15:
                    from platform_backend.modules.observability.backup_schedule import copies, pins, schedules

                    for table in (schedules, copies, pins):
                        table.create(connection, checkfirst=True)
                if version == 14:
                    from platform_backend.modules.observability.repository import signing_keys

                    signing_keys.create(connection, checkfirst=True)
                if version == 13:
                    from platform_backend.modules.observability.repository import deployments

                    deployments.create(connection, checkfirst=True)
                if version == 12:
                    from platform_backend.modules.observability.repository import zones

                    zones.create(connection, checkfirst=True)
                    schema = connection.get_execution_options().get(
                        "schema_translate_map", {}
                    ).get(None)
                    columns = inspect(connection).get_columns(
                        "catalog_projects", schema=schema
                    )
                    if "observability_zone_id" not in {c["name"] for c in columns}:
                        prefix = (
                            connection.dialect.identifier_preparer.quote_schema(schema) + "."
                            if schema else ""
                        )
                        connection.exec_driver_sql(
                            f"ALTER TABLE {prefix}catalog_projects "
                            "ADD COLUMN observability_zone_id VARCHAR "
                            f"REFERENCES {prefix}observability_zones (id)"
                        )
                if version == 11:
                    from platform_backend.modules.network.repository import devices, gateway, audit
                    for table in (devices, gateway, audit):
                        table.create(connection, checkfirst=True)
                    schema = connection.get_execution_options().get("schema_translate_map", {}).get(None)
                    columns = {c["name"] for c in inspect(connection).get_columns("control_jobs", schema=schema)}
                    qualified = (connection.dialect.identifier_preparer.quote_schema(schema) + "." if schema else "") + "control_jobs"
                    for name in ("actor_user_id", "actor_session_id"):
                        if name not in columns:
                            connection.exec_driver_sql("ALTER TABLE " + qualified + " ADD COLUMN " + name + " VARCHAR")
                if version == 10:
                    schema = (
                        connection.get_execution_options()
                        .get("schema_translate_map", {})
                        .get(None)
                    )
                    columns = {
                        c["name"]: c
                        for c in inspect(connection).get_columns(
                            "data_backup_targets", schema=schema
                        )
                    }
                    qualified = (
                        connection.dialect.identifier_preparer.quote_schema(schema)
                        + "."
                        if schema
                        else ""
                    ) + "data_backup_targets"
                    if engine.dialect.name == "postgresql":
                        connection.exec_driver_sql(
                            "ALTER TABLE "
                            + qualified
                            + " ALTER COLUMN vps_id DROP NOT NULL"
                        )
                        if "resource_id" not in columns:
                            resource_table = (
                                connection.dialect.identifier_preparer.quote_schema(
                                    schema
                                )
                                + "."
                                if schema
                                else ""
                            ) + "data_resources"
                            connection.exec_driver_sql(
                                "ALTER TABLE "
                                + qualified
                                + " ADD COLUMN resource_id VARCHAR REFERENCES "
                                + resource_table
                                + "(id)"
                            )
                    elif (
                        "resource_id" not in columns
                        or not columns["vps_id"]["nullable"]
                    ):
                        connection.exec_driver_sql(
                            "CREATE TABLE data_backup_targets_v10 (id VARCHAR PRIMARY KEY NOT NULL, payload TEXT NOT NULL, vps_id VARCHAR REFERENCES control_hosts(id), resource_id VARCHAR REFERENCES data_resources(id))"
                        )
                        connection.exec_driver_sql(
                            "INSERT INTO data_backup_targets_v10(id,payload,vps_id) SELECT id,payload,vps_id FROM data_backup_targets"
                        )
                        connection.exec_driver_sql("DROP TABLE data_backup_targets")
                        connection.exec_driver_sql(
                            "ALTER TABLE data_backup_targets_v10 RENAME TO data_backup_targets"
                        )
                if version == 9:
                    from platform_backend.modules.data.infra_repository import (
                        TABLES as infrastructure_tables,
                    )

                    metadata.create_all(connection, tables=infrastructure_tables)
                if version == 8:
                    from platform_backend.modules.data.repository import (
                        TABLES as data_tables,
                    )

                    metadata.create_all(connection, tables=data_tables)
                if version == 7:
                    from platform_backend.modules.secrets.repository import (
                        TABLES as secret_tables,
                    )

                    metadata.create_all(connection, tables=secret_tables)
                if version == 6:
                    from platform_backend.modules.projects.repository import (
                        TABLES as catalog_tables,
                    )

                    metadata.create_all(
                        connection,
                        tables=[table for table, _ in catalog_tables.values()],
                    )
                if version == 5:
                    from platform_backend.modules.identity.repository import TABLES
                    from .repository import host_projects

                    for table in TABLES.values():
                        table.create(connection, checkfirst=True)
                    host_projects.create(connection, checkfirst=True)
                if version == 4:
                    columns = {
                        column["name"]
                        for column in inspect(connection).get_columns(
                            "control_settings",
                            schema=connection.get_execution_options()
                            .get("schema_translate_map", {})
                            .get(None),
                        )
                    }
                    if "revision" not in columns:
                        schema = (
                            connection.get_execution_options()
                            .get("schema_translate_map", {})
                            .get(None)
                        )
                        qualified = (
                            connection.dialect.identifier_preparer.quote_schema(schema)
                            + "."
                            if schema
                            else ""
                        ) + "control_settings"
                        connection.execute(
                            text(
                                "ALTER TABLE "
                                + qualified
                                + " ADD COLUMN revision INTEGER NOT NULL DEFAULT 0"
                            )
                        )
                if version == 3:
                    inspector = inspect(connection)
                    target_schema = (
                        connection.get_execution_options()
                        .get("schema_translate_map", {})
                        .get(None)
                    )
                    for table in metadata.tables.values():
                        if not inspector.has_table(table.name, schema=target_schema):
                            continue
                        for index in table.indexes:
                            index.create(connection, checkfirst=True)
                connection.execute(
                    insert(versions).values(version=version, applied_at=time.time())
                )


def main():
    from .repository import Store

    store = Store()
    initialize(store.engine)
    print("Platform schema migrations applied")


if __name__ == "__main__":
    main()
