"""Native resource/credential provisioning, separated from browser privileges."""

import json
from platform_backend.infrastructure import traced_http
from psycopg import sql
from platform_backend.common.errors import DomainError
from .traced_drivers import connect_postgres
from .network import NetworkPolicy
from .valkey import ValkeyBrowser


class NativeAdministration:
    def __init__(self, networks):
        self.policy = NetworkPolicy(networks)
        self.kv = ValkeyBrowser(networks)

    def postgres(self, connection, credential, database=None):
        credentials = json.loads(credential)
        hosts = [connection.host, *connection.fallbackHosts]
        addresses = [self.policy.address(h, connection.port) for h in hosts]
        return connect_postgres(
            host=",".join(hosts),
            hostaddr=",".join(addresses),
            port=connection.port,
            user=credentials["user"],
            password=credentials["password"],
            dbname=database or connection.database,
            sslmode=connection.tlsMode,
            connect_timeout=5,
            autocommit=True,
            target_session_attrs="read-write",
            options="-c statement_timeout=30000 -c lock_timeout=5000",
        )

    def garage(self, connection, credential, operation, body=None, params=None):
        address = self.policy.address(connection.host, connection.port)
        credentials = json.loads(credential)
        if ":" in address:
            address = "[" + address + "]"
        # Managed Garage's administrative channel is private WireGuard HTTP.
        scheme = "http" if connection.tlsMode == "disable" else "https"
        with traced_http.Client(
            base_url=f"{scheme}://{address}:{connection.port}",
            headers={"Authorization": "Bearer " + credentials["adminToken"],"Host":connection.host},
            timeout=20,
            trust_env=False,
            follow_redirects=False,
        ) as client:
            method = "GET" if operation.startswith(("Get", "List")) else "POST"
            response = client.request(
                method, "/v2/" + operation, params=params, json=body, extensions={"sni_hostname":connection.host}
            )
            if response.status_code >= 400:
                raise DomainError(
                    "upstream_unavailable", "Garage administrative operation failed"
                )
            return response.json() if response.content else {}

    def create_database(self, connection, credential, resource):
        owner = "o_" + resource.id
        with self.postgres(connection, credential) as conn:
            if not conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname=%s", (owner,)
            ).fetchone():
                conn.execute(
                    sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(owner))
                )
            if not conn.execute(
                "SELECT 1 FROM pg_database WHERE datname=%s", (resource.name,)
            ).fetchone():
                conn.execute(
                    sql.SQL("CREATE DATABASE {} OWNER {}").format(
                        sql.Identifier(resource.name), sql.Identifier(owner)
                    )
                )
        with self.postgres(connection, credential, resource.name) as conn:
            conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            conn.execute(
                sql.SQL("GRANT USAGE,CREATE ON SCHEMA public TO {}").format(
                    sql.Identifier(owner)
                )
            )

    def postgres_grant(self, connection, credential, resource, login, password, access):
        with self.postgres(connection, credential) as conn:
            if not conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname=%s", (login,)
            ).fetchone():
                conn.execute(
                    sql.SQL(
                        "CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
                    ).format(sql.Identifier(login), sql.Literal(password))
                )
            else:
                conn.execute(
                    sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(
                        sql.Identifier(login), sql.Literal(password)
                    )
                )
            conn.execute(
                sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    sql.Identifier(resource.name), sql.Identifier(login)
                )
            )
        privileges = sql.SQL(
            "SELECT" if access == "read" else "SELECT,INSERT,UPDATE,DELETE"
        )
        with self.postgres(connection, credential, resource.name) as conn:
            conn.execute(
                sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(
                    sql.Identifier(login)
                )
            )
            conn.execute(
                sql.SQL("GRANT {} ON ALL TABLES IN SCHEMA public TO {}").format(
                    privileges, sql.Identifier(login)
                )
            )
            conn.execute(
                sql.SQL("GRANT {} ON ALL SEQUENCES IN SCHEMA public TO {}").format(
                    sql.SQL("SELECT" if access == "read" else "USAGE,SELECT"),
                    sql.Identifier(login),
                )
            )
            owner = "o_" + resource.id
            if conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname=%s", (owner,)
            ).fetchone():
                conn.execute(
                    sql.SQL(
                        "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public GRANT {} ON TABLES TO {}"
                    ).format(sql.Identifier(owner), privileges, sql.Identifier(login))
                )
                conn.execute(
                    sql.SQL(
                        "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public GRANT {} ON SEQUENCES TO {}"
                    ).format(
                        sql.Identifier(owner),
                        sql.SQL("SELECT" if access == "read" else "USAGE,SELECT"),
                        sql.Identifier(login),
                    )
                )
        return {"user": login, "password": password}

    def run_schema_migration(self, connection, credential, resource, operation, action):
        """Serialize migrations and use an expiring login scoped to the database owner."""
        from datetime import datetime, timedelta, timezone
        from hashlib import sha256
        from secrets import token_hex
        from platform_backend.infrastructure.delivery.resources import postgres_url

        owner = "o_" + resource.id
        login = "m_" + sha256((operation["id"] + resource.id).encode()).hexdigest()[:28]
        password = token_hex(32)
        with self.postgres(connection, credential, resource.name) as conn:
            conn.execute("SELECT pg_advisory_lock(hashtext(current_database()))")
            if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (owner,)).fetchone():
                raise DomainError("conflict", "Database has no managed schema owner")
            if conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (login,)).fetchone():
                raise DomainError("conflict", "Migration login already exists; reconcile before retry")
            expiry = datetime.now(timezone.utc) + timedelta(minutes=15)
            conn.execute(sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD {} VALID UNTIL {}").format(
                sql.Identifier(login), sql.Literal(password), sql.Literal(expiry.isoformat())))
            try:
                conn.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(owner), sql.Identifier(login)))
                conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    sql.Identifier(resource.name), sql.Identifier(login)))
                conn.execute(sql.SQL("ALTER ROLE {} IN DATABASE {} SET role TO {}").format(
                    sql.Identifier(login), sql.Identifier(resource.name), sql.Literal(owner)))
                action({"DATABASE_URL": postgres_url(connection, resource, {"user": login, "password": password})})
            finally:
                conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename=%s", (login,))
                conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(login)))
                conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(login)))

    def garage_bucket(self, connection, credential, resource):
        buckets = self.garage(connection, credential, "ListBuckets")
        existing = next(
            (b for b in buckets if resource.name in b.get("globalAliases", [])), None
        )
        return existing or self.garage(
            connection, credential, "CreateBucket", {"globalAlias": resource.name}
        )

    def garage_grant(self, connection, credential, resource, name, access):
        bucket = self.garage_bucket(connection, credential, resource)
        keys = self.garage(connection, credential, "ListKeys", params={"limit": 10000})
        current = next((k for k in keys if k["name"] == name), None)
        if current:
            key = self.garage(
                connection,
                credential,
                "GetKeyInfo",
                params={"id": current["id"], "showSecretKey": "true"},
            )
        else:
            key = self.garage(
                connection,
                credential,
                "CreateKey",
                {"name": name, "neverExpires": True},
            )
        self.garage(
            connection,
            credential,
            "AllowBucketKey",
            {
                "bucketId": bucket["id"],
                "accessKeyId": key["accessKeyId"],
                "permissions": {
                    "read": True,
                    "write": access == "write",
                    "owner": False,
                },
            },
        )
        return {
            "accessKeyId": key["accessKeyId"],
            "secretAccessKey": key["secretAccessKey"],
        }

    def kv_grant(
        self,
        connection,
        credential,
        resource,
        login,
        password,
        access,
        allow_scan=False,
    ):
        commands = [
            "+@read",
            "+ping",
            "+client|setinfo",
            "+client|setname",
            "+client|getname",
            "+watch", "+multi", "+exec", "+unwatch", "+discard",
        ]
        if access == "write":
            commands += ["+@write"]
        commands += [
            "-@admin",
            "-@dangerous",
            "-eval",
            "-evalsha",
            "-script",
            "-keys",
            "-scan",
        ]
        if allow_scan:
            commands += ["+scan"]
        for host in [connection.host, *connection.fallbackHosts]:
            direct = connection.model_copy(
                update={"host": host, "fallbackHosts": [], "sentinelHosts": []}
            )
            client = self.kv.client(direct, credential)
            try:
                client.execute_command(
                    "ACL",
                    "SETUSER",
                    login,
                    "reset",
                    "on",
                    ">" + password,
                    "~" + resource.name + ":*",
                    *commands,
                )
                client.execute_command("ACL", "SAVE")
            finally:
                client.close()
                client.connection_pool.disconnect()
        result = {"user": login, "password": password}
        admin = json.loads(credential)
        if "discoveryPassword" in admin:
            result["sentinelPassword"] = admin["discoveryPassword"]
        return result

    def revoke(self, connection, credential, resource, grant):
        if resource.kind == "postgresql-database":
            with self.postgres(connection, credential) as conn:
                conn.execute(
                    sql.SQL("ALTER ROLE {} NOLOGIN").format(sql.Identifier(grant.login))
                )
                conn.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename=%s AND pid<>pg_backend_pid()",
                    (grant.login,),
                )
        elif resource.kind == "s3-bucket":
            self.garage(
                connection, credential, "DeleteKey", params={"id": grant.externalId}
            )
        else:
            for host in [connection.host, *connection.fallbackHosts]:
                direct = connection.model_copy(
                    update={"host": host, "fallbackHosts": [], "sentinelHosts": []}
                )
                client = self.kv.client(direct, credential)
                try:
                    client.execute_command("CLIENT", "KILL", "USER", grant.login)
                    client.execute_command("ACL", "DELUSER", grant.login)
                    client.execute_command("ACL", "SAVE")
                finally:
                    client.close()
                    client.connection_pool.disconnect()
